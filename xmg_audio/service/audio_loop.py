"""真实的音频监听循环（W05/W06/W11 的落地点）。

在 W11 之前，服务只有「监听意图标志」，没有真正打开设备。这个模块把它补齐，
并把前面几卡的机制真正串起来：

    采集 → 降噪/增益 → 播报静音窗 → 唤醒判定 → 声纹 → 按词路由 → 通话 → 会话

三条关键约束：

1. **静音窗期间不判唤醒**（防播报自己唤醒自己），但**不影响「停」**——
   「停」由对话主循环的抢话识别处理，走的是另一条路。
2. **声纹拒绝不绕过**（W05）：`SpeakerGate.verify` 返回 False 就不拨号。
3. **用户手动暂停优先**（W11）：`listen_wanted` 为 False 时绝不自动打开设备。

设备不可用时不崩：明确记录原因，等设备回来再继续（由 `DeviceWatcher` 判断）。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

_log = logging.getLogger("xmg.service.audio")

__all__ = ["AudioLoop", "AudioLoopStatus"]

#: 采集读超时。短一点，好让停止信号及时生效。
READ_TIMEOUT = 0.5


class AudioLoopStatus:
    """循环的运行状态。供 `/api/audio` 与诊断读取。"""

    def __init__(self, *, started_at: float = 0.0) -> None:
        self.started_at = started_at
        self.running = False
        self.error = ""
        self.frames = 0
        self.wakes = 0
        self.rejected = 0
        self.noise_dropped = 0
        self.routed = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "error": self.error,
            "frames": self.frames,
            "wakes": self.wakes,
            "voiceprint_rejected": self.rejected,
            "noise_dropped": self.noise_dropped,
            "last_route": self.routed,
            "uptime": round(time.time() - self.started_at, 1) if self.started_at else 0.0,
        }


class AudioLoop:
    """把采集、唤醒、声纹、路由、通话串成一个循环。

    `mic` / `frontend` / `session_runner` 都可注入，便于用替身单测。
    """

    def __init__(
        self,
        service: Any,
        *,
        mic: Any = None,
        frontend: dict[str, Any] | None = None,
    ) -> None:
        self.service = service
        self._mic = mic
        self._frontend = frontend
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.status = AudioLoopStatus()

    # ---------------------------------------------------------------- 生命周期

    def start(self) -> tuple[bool, str]:
        if self._thread is not None and self._thread.is_alive():
            return False, "已经在运行"
        if not self.service.listen_wanted:
            return False, "用户已暂停监听，不自动打开设备"
        self._stop.clear()
        self.status = AudioLoopStatus(started_at=time.time())
        self._thread = threading.Thread(target=self._run, name="xmg-audio-loop", daemon=True)
        self._thread.start()
        return True, ""

    def stop(self) -> tuple[bool, str]:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=3.0)
        self.status.running = False
        return True, ""

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ---------------------------------------------------------------- 主循环

    def _run(self) -> None:
        try:
            self._loop()
        except Exception as exc:  # noqa: BLE001 - 设备/模型异常不能带崩服务
            _log.exception("音频循环退出")
            self.status.error = f"音频循环异常：{exc}"
        finally:
            self.status.running = False

    def _loop(self) -> None:
        cfg = self.service.cfg_getter()
        frontend = self._frontend
        if frontend is None:
            from ..audio.wake import build_frontend

            frontend = build_frontend(cfg)
        mic = self._mic
        if mic is None:
            from ..audio.input import AudioInput

            mic = AudioInput(device=cfg.audio.input_device)

        wake = frontend["wake"]
        voiceprint = frontend.get("voiceprint")
        quality = self.service.quality
        guard = self.service.playback_guard
        self.status.running = True
        _log.info("音频循环已启动")

        with mic:
            while not self._stop.is_set():
                # 用户手动暂停：立刻退出循环，释放设备
                if not self.service.listen_wanted:
                    _log.info("监听被暂停，释放麦克风")
                    break

                chunk = mic.read(timeout=READ_TIMEOUT)
                if chunk is None:
                    continue
                self.status.frames += 1

                # 1. 采集侧处理（降噪 / 增益）；整块噪声直接丢
                prepared = quality.prepare_capture(chunk, sr=getattr(mic, "sr", 16000))
                if prepared is None:
                    self.status.noise_dropped += 1
                    continue

                # 2. 播报静音窗内不判唤醒（防自唤醒）；「停」走会话抢话那条路
                if guard.muted():
                    continue

                # 3. 唤醒判定
                hit = wake.feed(prepared)
                if not hit:
                    continue
                self.status.wakes += 1
                _log.info("唤醒命中：%r", hit)

                # 4. 声纹：拒绝就不拨号（W05 禁止绕过）
                ok, score = self._verify(voiceprint, cfg, wake)
                if not ok:
                    self.status.rejected += 1
                    self.service.store.set_status(detail=f"声纹未通过（{score:.2f}），没有接通")
                    wake.reset()
                    continue
                wake.reset()

                # 5. 按词路由：只认这个身份，不读任何全局默认
                routed = self._route(hit)
                if routed is None:
                    self.service.store.set_status(detail=f"「{hit}」没有匹配到可通话的助手")
                    continue
                agent_id, agent_name = routed
                self.status.routed = agent_name

                # 6. 通话：准入失败就说明原因（不排队）
                result = self.service.calls.begin(agent_id, source="voice", cfg=cfg)
                if not result.ok:
                    self.service.store.set_status(detail=result.reason)
                    _log.info("唤醒未接通：%s", result.reason)
                    continue

                call = result.payload["call"]
                self.service._bump()
                try:
                    self._run_turn(frontend, mic, call, cfg, score)
                finally:
                    self.service.hangup(reason="voice")

    # ---------------------------------------------------------------- 子步骤

    def _verify(self, voiceprint: Any, cfg: Any, wake: Any) -> tuple[bool, float]:
        """声纹验证。未启用直接放行；启用后不可绕过。"""
        from ..core.speaker import SpeakerGate

        gate = getattr(self.service, "speaker", None)
        if gate is None:
            gate = SpeakerGate.from_frontend({"voiceprint": voiceprint}, cfg)
            self.service.speaker = gate
        if not gate.enabled:
            return True, 0.0
        outcome = gate.verify(wake.lookback())
        return outcome.ok, outcome.score

    def _route(self, word: str) -> tuple[str, str] | None:
        """唤醒词 → (agent_id, name)。**只用这个词，不看全局状态。**"""
        if word == "__first_callable__":  # WebUI 拨号用的显式旁路
            for item in self.service.agents():
                if item.get("callable"):
                    return item["agent_id"], item.get("name", item["agent_id"])
            return None

        from ..core.wake_routing import WakeRouter

        router = getattr(self.service, "wake", None)
        if router is None:
            router = WakeRouter()
            self.service.wake = router
        result = router.resolve(word, self.service.cfg_getter())
        if not result.matched:
            _log.info("唤醒词未匹配：%s", result.reason)
            return None
        return result.agent_id, result.agent_name

    def _run_turn(
        self,
        frontend: dict[str, Any],
        mic: Any,
        call: dict[str, Any],
        cfg: Any,
        score: float,
    ) -> None:
        """跑一轮对话。

        W06 的真实对话由 DialogSession 承担；这里把 W11 的播报守卫挂上去：
        播报开始记 speaking、结束记 finished（进入静音尾窗）。
        """
        from ..core.intents import Intents
        from ..core.session import DialogSession

        adapter = self.service._adapter_for_call(call)
        if adapter is None:
            self.service.store.set_status(detail="这个助手的通道还没接通")
            return

        guard = self.service.playback_guard
        pipeline = self.service.pipeline

        # 包一层播报管线，把播报状态喂给守卫
        class _GuardedPipeline:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def say(self, text: str) -> None:
                guard.note_speaking(max(0.6, len(text) / 6.0))
                self._inner.say(text)
                guard.note_finished(text)

            def feed_text(self, full: str, done: bool = False) -> None:
                self._inner.feed_text(full, done)
                if done:
                    guard.note_finished(full)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        session = DialogSession(
            asr=frontend["asr"],
            vad=frontend["vad"],
            audio_q=mic.queue,
            pipeline=_GuardedPipeline(pipeline),
            intents=Intents.from_config(cfg.dialog),
            status=self.service.store,
            greeting=cfg.persona.greeting,
            goodbye_text=cfg.persona.goodbye,
            idle_goodbye=cfg.persona.idle_goodbye,
            idle_hangup_sec=cfg.dialog.idle_hangup_sec,
            sr=getattr(mic, "sr", 16000),
            chunk=getattr(mic, "chunk", 512),
            stop_event=self._stop,
            voiceprint=frontend.get("voiceprint"),
            voiceprint_enabled=bool(cfg.wake.voiceprint.enabled),
        )
        from ..interfaces import WakeContext

        ctx = WakeContext(call_id=call["call_id"], speaker_score=score)
        try:
            session.run(adapter, ctx=ctx, agent_label=call["agent_name"])
        finally:
            guard.note_finished()