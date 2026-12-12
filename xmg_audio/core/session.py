"""对话状态机 DialogSession：只依赖接口的非阻塞主循环。

把 `legacy/voice_bot.py` 的 `conversation()` 改写成与具体 Agent / TTS 无关的状态机：
- Agent 只经 `interfaces.AgentAdapter`；
- 播报只经 `SpeechPipeline`（duck-typed，便于单测注入替身）；
- 意图判断只经 `Intents`；
- 语音前端只经 `ASR` + `VadTracker` + `audio_q`。

为什么保持非阻塞轮询（D1）：
播报期间主循环必须每 ~120ms 抽一次麦克风短窗口做抢话识别（「停」/「退下」），
同时还要轮询后台 Agent 的流式回复和异步转交结果；任何一步阻塞都会让「停」变迟钝。
"""
from __future__ import annotations

import logging
import queue
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from typing import Any

import numpy as np

from ..audio.asr import (
    NOISE_RMS_MAX,
    STEADY_CV_MAX,
    is_loop_hallucination,
    is_steady_low_energy_noise,
    noise_envelope,
)
from ..audio.vad import VadTracker, collect_utterance
from ..interfaces import AgentAdapter, WakeContext
from .intents import Intents

_log = logging.getLogger("xmg.core.session")

__all__ = ["DialogSession", "barge_stop"]

DEFAULT_SR = 16000
DEFAULT_CHUNK = 512
DEFAULT_IDLE_HANGUP = 25.0
DEFAULT_READY_TIMEOUT = 1.5
DEFAULT_GOODBYE_TIMEOUT = 5.0
DEFAULT_POLL_SLEEP = 0.05
DEFAULT_BARGE_SLEEP = 0.12

# ready()/open() 在别的线程里跑时，用它表示「硬停止已经打断，别把返回值当成失败」。
_STOPPED = object()


def _drain(audio_q: queue.Queue[np.ndarray]) -> None:
    """丢弃队列里积压的音频块（播完/打断后清掉扬声器回采）。"""
    while True:
        try:
            audio_q.get_nowait()
        except queue.Empty:
            return


def barge_stop(
    asr: Any,
    audio_q: queue.Queue[np.ndarray],
    buf: deque[np.ndarray],
    spoken: str,
    intents: Intents,
    *,
    sr: int = DEFAULT_SR,
    chunk: int = DEFAULT_CHUNK,
) -> str:
    """播音时拿最近一小段音频去认「停」或「退下」，不等整句说完。

    回声对得上刚念的词就丢掉。返回 `"stop"` / `"exit"` / `""`。
    """
    got = False
    while True:
        try:
            buf.append(audio_q.get_nowait())
            got = True
        except queue.Empty:
            break
    min_chunks = max(1, int(0.35 * sr // chunk))
    if not got or len(buf) < min_chunks:
        return ""
    window_chunks = max(1, int(0.9 * sr // chunk))
    samples = np.concatenate(list(buf)[-window_chunks:])
    text = asr.transcribe(samples)
    if not text or intents.is_echo(text, spoken):
        return ""
    if intents.is_hangup(text):
        _log.info("播报中识别到挂断：%r", text)
        return "hangup"
    if intents.is_exit(text):
        _log.info("播报中识别到退下打断：%r", text)
        return "exit"
    if intents.is_stop(text):
        _log.info("播报中识别到停播打断：%r", text)
        return "stop"
    return ""


class DialogSession:
    """一次唤醒后的多轮对话状态机。"""

    def __init__(
        self,
        asr: Any,
        vad: VadTracker,
        audio_q: queue.Queue[np.ndarray],
        pipeline: Any,
        intents: Intents,
        status: Any = None,
        *,
        greeting: str = "我在",
        goodbye_text: str = "好，退下了",
        idle_goodbye: str = "先挂了，叫我再说。",
        idle_hangup_sec: float = DEFAULT_IDLE_HANGUP,
        sr: int = DEFAULT_SR,
        chunk: int = DEFAULT_CHUNK,
        ready_timeout: float = DEFAULT_READY_TIMEOUT,
        goodbye_timeout: float = DEFAULT_GOODBYE_TIMEOUT,
        poll_sleep: float = DEFAULT_POLL_SLEEP,
        barge_sleep: float = DEFAULT_BARGE_SLEEP,
        utter_max_wait: float = 0.5,
        utter_end_silence: float = 0.4,
        utter_max_len: float = 12.0,
        stop_event: threading.Event | None = None,
        voiceprint: Any = None,
        voiceprint_enabled: bool = False,
        hangup_event: threading.Event | None = None,
        call_id: str = "",
    ) -> None:
        self.asr = asr
        self.vad = vad
        self.audio_q = audio_q
        self.pipeline = pipeline
        self.intents = intents
        self.status = status
        # T07：本通电话的挂断信号。与全局硬停止分开：
        # 挂断只结束语音交互，硬停止才释放麦克风。
        self.hangup_event = hangup_event
        self.call_id = call_id

        self.greeting = greeting
        self.goodbye_text = goodbye_text
        self.idle_goodbye = idle_goodbye
        self.idle_hangup_sec = float(idle_hangup_sec)
        self.sr = int(sr)
        self.chunk = int(chunk)
        self.ready_timeout = float(ready_timeout)
        self.goodbye_timeout = float(goodbye_timeout)
        self.poll_sleep = float(poll_sleep)
        self.barge_sleep = float(barge_sleep)
        self.utter_max_wait = float(utter_max_wait)
        self.utter_end_silence = float(utter_end_silence)
        self.utter_max_len = float(utter_max_len)
        self.stop_event = stop_event
        self.voiceprint = voiceprint
        self.voiceprint_enabled = bool(voiceprint_enabled)

    # ---------------------------------------------------------------- 主循环

    def run(
        self,
        adapter: AgentAdapter,
        *,
        ctx: WakeContext | None = None,
        agent_label: str = "",
        fallback_factory: Callable[[], tuple[AgentAdapter, str]] | None = None,
    ) -> str:
        """执行一次唤醒对话直到挂断；返回结束原因（exit / idle / reconnect / stopped / error）。

        唤醒期间任何 Agent 异常都不会向外抛出，确保网关主循环能安全回到等唤醒词。
        """
        wake_ctx = ctx or WakeContext(call_id=str(uuid.uuid4()))
        if self._stopping():
            return "stopped"
        active_adapter, active_label, how = self._open_with_fallback(
            adapter, agent_label, wake_ctx, fallback_factory
        )
        if how == "stopped" or self._stopping():
            self._safe_close(active_adapter)
            return "stopped"
        if active_adapter is None:
            self._goodbye("刚才没接上，请再唤醒我。")
            return "open_failed"

        live: deque[np.ndarray] = deque(maxlen=max(1, int(1.6 * self.sr // self.chunk)))
        queued_speech: deque[str] = deque()
        turn_streaming = False

        try:
            if self._stopping():
                return "stopped"
            self.pipeline.say(self.greeting)
            _drain(self.audio_q)
            self.vad.reset()
            last_activity = time.monotonic()

            # 播「我在」期间同时给异步握手型适配器（如 hermes_desktop）一点确认时间；
            # 若超时仍未 ready 且配了 fallback，立刻切到 fallback。
            # 等待期间硬停止：立刻返回，不念「请打开要接入的对话」。
            active_adapter, active_label, how = self._ensure_ready_or_fallback(
                active_adapter, active_label, wake_ctx, fallback_factory
            )
            if how == "stopped" or self._stopping():
                self._safe_close(active_adapter)
                return "stopped"
            if how == "hangup" or self._hung_up():
                # 连接中被挂断：直接收尾，不要念「请打开要接入的对话」。
                self._safe_close(active_adapter)
                return "hangup"
            if active_adapter is None:
                self._goodbye("请打开要接入的对话，再唤醒我。")
                return "not_ready"

            while not self._stopping():
                # 0. 本次通话已被要求挂断（目标窗口关闭 / 悬浮球 / 语音挂断）。
                #    立刻停止收音与播放、丢弃缓存音频，不念告别语。
                if self._hung_up():
                    self._cut_playback(active_adapter, queued_speech)
                    _drain(self.audio_q)
                    return "hangup"
                # 1. 轮询 Agent 进展（流式回复 / 后台转交结果 / 异常）
                try:
                    update = active_adapter.poll()
                except Exception as exc:  # noqa: BLE001 - Agent 异常不得带崩网关
                    _log.exception("Agent poll 异常：%s", exc)
                    self._goodbye("刚才出了点问题，你可以再叫我。")
                    return "error"

                if update is not None:
                    last_activity = time.monotonic()
                    if update.reconnect:
                        self._goodbye(update.error or "连接已断开，请再唤醒我。")
                        return "reconnect"
                    if update.error:
                        turn_streaming = False
                        self._speak_or_queue(update.error, queued_speech)
                    elif turn_streaming:
                        self.pipeline.feed_text(update.text, done=update.done)
                        if update.done:
                            turn_streaming = False
                            if update.text:
                                self._set_status(saying=update.text[:180])
                    elif update.text:
                        # 非当前流式轮次的新文本（典型场景：router 后台转交任务完成）
                        # 正在播报时排队不插播，播完再念。
                        self._speak_or_queue(update.text, queued_speech)

                # 2. 排队的转交结果：等当前播报安静后再念
                if queued_speech and not self.pipeline.busy():
                    msg = queued_speech.popleft()
                    self.pipeline.say(msg)
                    self._set_status(saying=msg[:180])
                    _drain(self.audio_q)
                    live.clear()
                    self.vad.reset()
                    last_activity = time.monotonic()
                    continue

                # 3. 播报中：只认「停」或「退下」抢话
                if self.pipeline.busy():
                    cmd = barge_stop(
                        self.asr,
                        self.audio_q,
                        live,
                        self.pipeline.last_spoken,
                        self.intents,
                        sr=self.sr,
                        chunk=self.chunk,
                    )
                    if cmd == "hangup":
                        # 语音挂断：结束这通电话，不念告别语过长等待。
                        self._cut_playback(active_adapter, queued_speech)
                        _drain(self.audio_q)
                        self._goodbye("挂了。")
                        self._set_status(phase="待机", detail="语音挂断")
                        return "hangup"
                    if cmd == "exit":
                        self._halt_all(active_adapter, queued_speech)
                        self._goodbye(self.goodbye_text)
                        self._set_status(phase="待机", detail="说「退下」结束了对话")
                        return "exit"
                    if cmd == "stop":
                        self._halt_all(active_adapter, queued_speech)
                        turn_streaming = False
                        _drain(self.audio_q)
                        live.clear()
                        self.vad.reset()
                    last_activity = time.monotonic()
                    time.sleep(self.barge_sleep)
                    continue

                # 4. 刚停播后的 0.6s 静音窗：丢掉尾音回采
                if self.pipeline.muted():
                    _drain(self.audio_q)
                    time.sleep(self.poll_sleep)
                    continue

                # 5. 更新面板状态并采集用户下一句话
                pending = self._is_pending(active_adapter)
                if pending:
                    self._set_status(phase="在想", detail=active_label)
                else:
                    self._set_status(phase="在听", detail="")

                utter = collect_utterance(
                    self.vad,
                    self.audio_q,
                    sr=self.sr,
                    max_wait=min(self.utter_max_wait, 0.12) if pending else self.utter_max_wait,
                    end_silence=self.utter_end_silence,
                    max_len=self.utter_max_len,
                    cancel=self.stop_event,
                )
                self.vad.reset()
                if utter is None or len(utter) < int(self.sr * 0.25):
                    idle = time.monotonic() - last_activity
                    if (
                        idle > self.idle_hangup_sec
                        and not self._is_pending(active_adapter)
                        and not queued_speech
                    ):
                        _log.info("%.0fs 无人说话，自动挂断", idle)
                        self._goodbye(self.idle_goodbye)
                        return "idle"
                    continue

                # 6. 噪声门、识别、幻觉与声纹。没通过的不当作用户打断，也不提交。
                if is_steady_low_energy_noise(utter, sr=self.sr):
                    rms, cv = noise_envelope(utter, sr=self.sr)
                    _log.info(
                        "丢弃稳态低能量噪声：rms=%.4f cv=%.2f（门槛 rms<%.3f 且 cv<%.2f）",
                        rms,
                        cv,
                        NOISE_RMS_MAX,
                        STEADY_CV_MAX,
                    )
                    continue
                text = self.asr.transcribe(utter)
                if not text:
                    continue
                if is_loop_hallucination(text):
                    _log.info("丢弃重复字幻觉：%r", text)
                    continue
                if self._voiceprint_rejects(utter):
                    continue
                if self.intents.is_echo(text, self.pipeline.last_spoken):
                    _log.debug("丢弃回声：%r", text)
                    continue
                _log.info("识别到：%r", text)
                self._set_status(heard=text)

                if self.intents.is_hangup(text):
                    self._cut_playback(active_adapter, queued_speech)
                    _drain(self.audio_q)
                    self._goodbye("挂了。")
                    self._set_status(phase="待机", detail="语音挂断")
                    return "hangup"
                if self.intents.is_exit(text):
                    self._halt_all(active_adapter, queued_speech)
                    self._goodbye(self.goodbye_text)
                    self._set_status(phase="待机", detail="说「退出」结束了对话")
                    return "exit"
                if self.intents.is_stop(text):
                    self._halt_all(active_adapter, queued_speech)
                    turn_streaming = False
                    _drain(self.audio_q)
                    continue

                # 7. 提交给 Agent
                last_activity = time.monotonic()
                if self._is_pending(active_adapter):
                    continue
                try:
                    submitted = active_adapter.submit(text)
                except Exception as exc:  # noqa: BLE001 - 提交异常不得带崩网关
                    _log.exception("Agent submit 异常：%s", exc)
                    self.pipeline.say("刚才没接上，你再说一遍。")
                    _drain(self.audio_q)
                    continue

                if submitted:
                    self.pipeline.begin_turn(agent_label=active_label)
                    turn_streaming = True
                    self._set_status(phase="在想", detail=active_label)
                else:
                    self._goodbye("刚才没接上，请再唤醒我。")
                    return "submit_failed"
            self._cut_playback(active_adapter, queued_speech)
            return "stopped"
        finally:
            self._safe_close(active_adapter)

    # ---------------------------------------------------------------- 内部辅助

    def _open_with_fallback(
        self,
        adapter: AgentAdapter,
        label: str,
        ctx: WakeContext,
        fallback_factory: Callable[[], tuple[AgentAdapter, str]] | None,
    ) -> tuple[AgentAdapter | None, str, str]:
        if self._stopping():
            return None, "", "stopped"
        try:
            result = self._call_until_stop(lambda: adapter.open(ctx))
        except Exception as exc:  # noqa: BLE001 - 主适配器 open 崩了时切 fallback
            _log.exception("Agent %s open 失败：%s", getattr(adapter, "id", ""), exc)
            self._safe_close(adapter)
            if self._stopping():
                return None, "", "stopped"
            if fallback_factory is None:
                return None, "", "failed"
            return self._switch_to_fallback(fallback_factory, ctx)
        if result is _STOPPED or self._stopping():
            self._safe_close(adapter)
            return None, "", "stopped"
        return adapter, label, "ok"

    def _ensure_ready_or_fallback(
        self,
        adapter: AgentAdapter,
        label: str,
        ctx: WakeContext,
        fallback_factory: Callable[[], tuple[AgentAdapter, str]] | None,
    ) -> tuple[AgentAdapter | None, str, str]:
        found = self._poll_ready(adapter, label)
        if found[2] == "ok":
            return found
        if found[2] == "hangup" or self._hung_up():
            self._safe_close(adapter)
            return None, "", "hangup"
        if found[2] == "stopped" or self._stopping():
            self._safe_close(adapter)
            return None, "", "stopped"

        if fallback_factory is None:
            # 没有 fallback：给一次最终判断（attach_ui 类适配器可能刚 ack）
            try:
                state = self._call_until_stop(adapter.ready)
            except Exception as exc:  # noqa: BLE001
                _log.debug("Agent ready() 复查异常：%s", exc)
                state = False
            if state is _STOPPED or self._stopping():
                self._safe_close(adapter)
                return None, "", "stopped"
            if state:
                return adapter, label, "ok"
            _log.warning("Agent %s 在 %.1fs 内未就绪且无 fallback", getattr(adapter, "id", ""), self.ready_timeout)
            self._safe_close(adapter)
            return None, "", "failed"

        _log.warning("Agent %s 在 %.1fs 内未就绪，切换到 fallback", getattr(adapter, "id", ""), self.ready_timeout)
        self._safe_close(adapter)
        if self._stopping():
            return None, "", "stopped"
        return self._switch_to_fallback(fallback_factory, ctx)

    def _switch_to_fallback(
        self,
        fallback_factory: Callable[[], tuple[AgentAdapter, str]],
        ctx: WakeContext,
    ) -> tuple[AgentAdapter | None, str, str]:
        if self._stopping():
            return None, "", "stopped"
        try:
            created = self._call_until_stop(fallback_factory)
        except Exception as exc:  # noqa: BLE001
            _log.exception("Fallback Agent 启动失败：%s", exc)
            return None, "", "failed"
        if created is _STOPPED or self._stopping():
            if isinstance(created, tuple) and created:
                self._safe_close(created[0])
            return None, "", "stopped"
        if not isinstance(created, tuple):
            return None, "", "failed"
        fb_adapter, fb_label = created
        try:
            opened = self._call_until_stop(lambda: fb_adapter.open(ctx))
        except Exception as exc:  # noqa: BLE001
            _log.exception("Fallback Agent 启动失败：%s", exc)
            self._safe_close(fb_adapter)
            return None, "", "failed"
        if opened is _STOPPED or self._stopping():
            self._safe_close(fb_adapter)
            return None, "", "stopped"
        found = self._poll_ready(fb_adapter, fb_label)
        if found[2] == "ok":
            self._set_status(agent=getattr(fb_adapter, "id", ""), agent_label=fb_label)
            return fb_adapter, fb_label, "ok"
        self._safe_close(fb_adapter)
        if found[2] == "stopped" or self._stopping():
            return None, "", "stopped"
        return None, "", "failed"

    def _poll_ready(self, adapter: AgentAdapter, label: str) -> tuple[AgentAdapter | None, str, str]:
        """等到 ready、超时、硬停止或本次挂断。第三项是 ok / timeout / stopped / hangup / error。"""
        deadline = time.monotonic() + self.ready_timeout
        while not self._stopping():
            # T07：连接中也要能挂断，不能把 ready_timeout 等满。
            if self._hung_up():
                return adapter, label, "hangup"
            try:
                state = self._call_until_stop(adapter.ready)
            except Exception as exc:  # noqa: BLE001
                _log.warning("Agent ready() 异常：%s", exc)
                return adapter, label, "error"
            if state is _STOPPED or self._stopping():
                return adapter, label, "stopped"
            if state:
                return adapter, label, "ok"
            if time.monotonic() >= deadline:
                return adapter, label, "timeout"
            time.sleep(self.poll_sleep)
        return adapter, label, "stopped"

    def _call_until_stop(self, fn: Callable[[], Any]) -> Any:
        """调用 fn；硬停止置位后立刻返回，不等 fn 自己结束。

        适配器约定是立即返回，但 ready()/open() 一旦卡住，主循环就不能再看 stop_event。
        放到短命线程里轮询，硬停止才能在超时用完之前退出，并且不念告别语。
        """
        if self._stopping():
            return _STOPPED
        if self.stop_event is None:
            return fn()
        box: dict[str, Any] = {}

        def _run() -> None:
            try:
                box["value"] = fn()
            except Exception as exc:  # noqa: BLE001 - 交给调用方原来的 except
                box["error"] = exc

        thread = threading.Thread(target=_run, name="xmg-cancellable", daemon=True)
        thread.start()
        while thread.is_alive():
            if self._stopping():
                return _STOPPED
            thread.join(self.poll_sleep)
        if self._stopping():
            return _STOPPED
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def _cut_playback(self, adapter: AgentAdapter | None, queued_speech: deque[str]) -> None:
        """硬停止收尾：清掉待播队列并停播，但不把相位改成「已停」，也不念告别语。"""
        queued_speech.clear()
        try:
            self.pipeline.stop(arm_mute=False)
        except Exception as exc:  # noqa: BLE001
            _log.warning("pipeline.stop 失败：%s", exc)
        if adapter is None:
            return
        try:
            adapter.cancel()
        except Exception as exc:  # noqa: BLE001
            _log.warning("adapter.cancel 失败：%s", exc)

    def _speak_or_queue(self, text: str, queued_speech: deque[str]) -> None:
        if not text:
            return
        if self.pipeline.busy():
            queued_speech.append(text)
            return
        self.pipeline.say(text)
        self._set_status(saying=text[:180])

    def _halt_all(self, adapter: AgentAdapter, queued_speech: deque[str]) -> None:
        queued_speech.clear()
        try:
            self.pipeline.stop()
        except Exception as exc:  # noqa: BLE001
            _log.warning("pipeline.stop 失败：%s", exc)
        try:
            adapter.cancel()
        except Exception as exc:  # noqa: BLE001
            _log.warning("adapter.cancel 失败：%s", exc)

    def _goodbye(self, text: str) -> None:
        """退出前念一句确认。硬停止置位后立刻停播返回，不再把告别语的超时等满。"""
        if not text or self._stopping():
            return
        try:
            self.pipeline.say(text)
            self._set_status(saying=text[:180])
            deadline = time.monotonic() + self.goodbye_timeout
            while time.monotonic() < deadline:
                if self._stopping():
                    self.pipeline.stop(arm_mute=False)
                    return
                if not self.pipeline.busy():
                    return
                time.sleep(min(0.05, self.poll_sleep))
            if self._stopping():
                self.pipeline.stop(arm_mute=False)
                return
            self.pipeline.stop(arm_mute=False)
        except Exception as exc:  # noqa: BLE001
            _log.debug("播报告别语失败：%s", exc)

    def _is_pending(self, adapter: AgentAdapter) -> bool:
        try:
            return bool(adapter.pending)
        except Exception as exc:  # noqa: BLE001
            _log.debug("读取 adapter.pending 失败：%s", exc)
            return False

    def _safe_close(self, adapter: AgentAdapter | None) -> None:
        if adapter is None:
            return
        try:
            adapter.close()
        except Exception as exc:  # noqa: BLE001
            _log.warning("关闭 Agent 适配器失败：%s", exc)

    def _set_status(self, **kw: Any) -> None:
        if self.status is None:
            return
        try:
            self.status.set_status(**kw)
        except Exception as exc:  # noqa: BLE001
            _log.debug("写状态失败：%s", exc)

    def _stopping(self) -> bool:
        return self.stop_event is not None and self.stop_event.is_set()

    def _hung_up(self) -> bool:
        """本次通话是否已被要求挂断（窗口关闭 / 悬浮球 / 语音挂断）。"""
        return self.hangup_event is not None and self.hangup_event.is_set()

    def _voiceprint_rejects(self, samples: np.ndarray) -> bool:
        """已开启且已注册时，分数低于阈值就丢掉这一句。未注册放行。"""
        vp = self.voiceprint
        if vp is None or not self.voiceprint_enabled:
            return False
        if getattr(vp, "enrolled", None) is not True:
            return False
        try:
            ok, score = vp.verify(samples)
        except Exception as exc:  # noqa: BLE001 - 校验器坏了不能把用户闷死
            _log.warning("声纹校验失败，本句放行：%s", exc)
            return False
        if ok:
            return False
        threshold = float(getattr(vp, "threshold", 0.50))
        _log.info("声纹拒绝本句：score=%.3f < %.2f", score, threshold)
        return True
