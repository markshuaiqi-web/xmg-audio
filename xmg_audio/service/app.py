"""后台服务进程：把配置、音频、唤醒、通话、WebUI、MCP 装在一起（W01）。

与 OLD 的 `desktop.py` 的差别：
- 没有窗口对象、没有 WebKit 回调、没有悬浮球。
- 生命周期由锁 + 实例记录裁决，而不是由窗口关闭决定。
- 浏览器可以随时关掉，服务继续待唤醒。
"""
from __future__ import annotations

import logging
import os
import signal
import threading
import time
import uuid
from typing import Any

from .. import __version__
from .. import config as cfg_mod
from ..core.identity import IdentityStore
from ..platform import paths
from .instance import (
    InstanceRecord,
    RecordHeartbeat,
    acquire_lock,
    find_live_instance,
    pick_port,
    read_record,
    release_lock,
    terminate_pid,
)

_log = logging.getLogger("xmg.service")

__all__ = ["GatewayService", "run_service"]


class GatewayService:
    """后台服务对象。音频与通话都在本进程内。"""

    def __init__(self, *, listen: bool = True) -> None:
        self.cfg_getter = cfg_mod.get
        self.started_at = 0.0
        self.instance_id = uuid.uuid4().hex
        self.listen_wanted = bool(listen)
        self._stop_event = threading.Event()
        self._restart_event = threading.Event()
        self.admin: Any = None
        # W06：全局唯一通话由 CallManager 持有
        from ..core.call import CallManager

        self.calls = CallManager()
        self._agents: list[dict[str, Any]] = []
        self._pairs: list[dict[str, Any]] = []
        self._channel: Any = None
        self._channels: dict[str, Any] = {}
        self._heartbeat: RecordHeartbeat | None = None
        self.mcp: Any = None
        self.mcp_http: Any = None
        # W05：唤醒词路由与声纹策略
        self.wake: Any = None
        self.speaker: Any = None
        # W08：当前实时连接（跟随通话，挂断即释放）
        self.realtime: Any = None
        # W11：音频质量、播报守卫、设备看护
        from ..audio.quality import AudioQuality, DeviceWatcher, PlaybackGuard

        self.quality = AudioQuality()
        self.playback_guard = PlaybackGuard()
        self.devices = DeviceWatcher()
        # 真实音频循环（W11 补齐）
        self.audio_loop: Any = None
        # 故障修复（F01）：正式服务必须真的创建状态总线与播报管线。
        # 早先 audio_loop 访问 `self.service.store` 会 AttributeError，
        # 因为只有测试替身建了它。
        from ..core.status import StatusStore

        self.store = StatusStore(initial={
            "phase": "待机",
            "voice": cfg_mod.get().tts.active_voice,
            "agent": "",
            "agent_label": "",
        })
        self.pipeline = self._build_pipeline()
        self.record = InstanceRecord(instance=self.instance_id, version=__version__)
        #: 状态订阅（SSE）
        self._subscribers: list[Any] = []
        self._sub_lock = threading.Lock()
        self.status: Any = None

    def _build_pipeline(self) -> Any:
        """构造播报管线（系统语音 + 已配置的 TTS Provider）。

        F01 要求先接本地 Sherpa 和系统语音，不需要云端 Key。
        Provider 构造失败只警告，不影响其余降级路径。
        """
        from ..tts.pipeline import SpeechPipeline
        from ..tts.system import SystemTTS

        providers: dict[str, Any] = {}
        try:
            providers["system"] = SystemTTS("system", {"type": "system"})
        except Exception as exc:  # noqa: BLE001
            _log.warning("系统语音不可用：%s", exc)
        try:
            from ..tts.edge import EdgeTTS

            providers["edge"] = EdgeTTS("edge", {"type": "edge"})
        except Exception as exc:  # noqa: BLE001
            _log.debug("Edge TTS 不可用（不影响本地路径）：%s", exc)
        return SpeechPipeline(
            _NoopPlayer(out=self.store),
            providers,
            status=self.store,
            cfg=self.cfg_getter,
        )

    def _channel_for(self, agent_id: str) -> Any:
        """取（或建）某个身份的 Hermes 通道。

        运行后持久缓存在 `self._channels` 里，这样一轮对话中途不会重建。
        """
        from ..channels.hermes import HermesChannel

        cached = self._channels.get(agent_id)
        if cached is not None:
            return cached
        store = IdentityStore()
        cfg = cfg_mod.reload()
        identity = store.by_id(agent_id, cfg)
        if identity is None:
            return None
        channel = store.channel_of(agent_id, cfg) or {}
        if channel.get("platform") not in (None, "", "hermes"):
            return None
        channel = HermesChannel(
            agent_id=agent_id,
            bridge_dir=self._hermes_bridge_dir(channel),
            bound_session=str(channel.get("session_ref") or ""),
        )
        self._channels[agent_id] = channel
        return channel

    def _hermes_bridge_dir(self, channel: dict[str, Any]) -> Any:
        """Hermes 桥目录。

        插件只会读写它自己的 data 目录，所以**必须**用那个路径；
        换目录等于插件失联。旧版网关已确认退出（单实例锁保证），不会争抢。
        """
        from pathlib import Path

        configured = str(channel.get("bridge") or "").strip()
        if configured:
            return Path(configured).expanduser()
        return Path.home() / "Library/Application Support/Hermes/plugin-files/data/mavis-voice-status"

    # ---------------------------------------------------------------- 启动

    def boot(self, *, take_over: bool = False, port: int | None = None) -> tuple[bool, str]:
        """占锁、选端口、起管理接口。返回 `(成功, 说明)`。"""
        existing = find_live_instance()
        if existing is not None:
            return False, (
                f"已有实例在运行：pid {existing.pid}，"
                f"地址 {existing.base_url}（用 `xmg status` 查看）"
            )

        ok, reason = acquire_lock(take_over=take_over)
        if not ok:
            return False, reason

        cfg = self.cfg_getter()
        host = cfg.service.host or "127.0.0.1"
        preferred = int(port if port is not None else cfg.service.port)
        chosen, note = pick_port(host, preferred)
        if note:
            _log.warning(note)

        from ..server.admin import AdminServer

        self.admin = AdminServer(
            host=host,
            port=chosen,
            allowed_hosts=list(cfg.security.allowed_hosts),
            require_token=bool(cfg.security.require_token),
        )
        self.admin.service = self
        actual = self.admin.start()
        self.started_at = time.time()

        # W02：MCP 端点与实例一起启动，地址写进同一份 instance.json。
        mcp_port = 0
        if cfg.mcp.enabled:
            from ..mcp.server import McpServer
            from ..mcp.transport import McpHttpServer

            self.mcp = McpServer(service=self, ttl=int(cfg.mcp.ticket_ttl))
            self.mcp_http = McpHttpServer(
                self.mcp,
                host=cfg.mcp.host or "127.0.0.1",
                port=int(cfg.mcp.port),
                path=cfg.mcp.path or "/mcp",
            )
            try:
                mcp_port = self.mcp_http.start()
            except OSError as exc:
                _log.warning("MCP 端点启动失败（不影响管理接口）：%s", exc)
                self.mcp_http = None

        self.record = InstanceRecord(
            pid=__import__("os").getpid(),
            instance=self.instance_id,
            host=host,
            port=actual,
            mcp_port=mcp_port,
            version=__version__,
            started_at=self.started_at,
            listening=self.listen_wanted,
            agents=len(self._agents),
        )
        self.record.extra["port_note"] = note
        self._heartbeat = RecordHeartbeat(self.record)
        self._heartbeat.start()

        # W05：启动时用磁盘上的身份重建词表，避免重启后唤醒表为空。
        # 失败不阻断启动——词表为空只是「暂时不能唤醒」，服务仍可管理。
        try:
            self.reload_agents()
            plan = self.refresh_wake_table()
            if not plan.get("ok"):
                _log.info("启动时未能构建唤醒表：%s", plan.get("error"))
            # 故障修复（F01 第 4 条）：词表建好之后要真的启动音频循环。
            # 早先只重建词表、不启动循环，页面显示「待唤醒」但根本没在听。
            if self.listen_wanted:
                self._start_audio_loop()
        except Exception as exc:  # noqa: BLE001
            _log.warning("启动时构建唤醒表失败：%s", exc)
        _log.info("服务已启动：http://%s:%d（实例 %s）", host, actual, self.instance_id)
        return True, f"http://{host}:{actual}/"

    def shutdown(self) -> None:
        self._stop_event.set()
        if getattr(self, "audio_loop", None) is not None:
            try:
                self.audio_loop.stop()
            except Exception as exc:  # noqa: BLE001
                _log.debug("停止音频循环失败：%s", exc)
        if self._heartbeat is not None:
            self._heartbeat.stop()
            self._heartbeat = None
        if self.mcp_http is not None:
            try:
                self.mcp_http.stop()
            except Exception as exc:  # noqa: BLE001
                _log.debug("停止 MCP 端点失败：%s", exc)
            self.mcp_http = None
        if self.admin is not None:
            try:
                self.admin.stop()
            except Exception as exc:  # noqa: BLE001
                _log.debug("停止管理接口失败：%s", exc)
            self.admin = None
        release_lock()
        _log.info("服务已退出")

    # ---------------------------------------------------------------- 外部契约

    def state(self) -> dict[str, Any]:
        """当前状态快照。WebUI 概览页与 `/state` 都读这里。"""
        call = self._current_call()
        # 用 agents() 而不是 _agents：后者是原始身份列表，没有算过 callable，
        # 直接过滤会恒为 0（首页「可呼叫」显示 0 但列表里明明有可通话身份）。
        enriched = self.agents()
        callable_agents = [a for a in enriched if a.get("callable")]
        return {
            "ok": True,
            "version": __version__,
            "instance": self.instance_id,
            "port": getattr(self.admin, "port", 0),
            "uptime": round(time.time() - self.started_at, 1) if self.started_at else 0.0,
            "listening": self.listen_wanted,
            # 故障修复（F01 第 4 条）：相位必须反映**真实**循环状态，
            # 不能只看「监听意愿」。意愿为真但循环起不来时显示原因。
            "phase": _phase(call, self.listen_wanted, self.audio_loop_status()),
            "call": call,
            "agents_total": len(enriched),
            "agents_callable": len(callable_agents),
            "agents_failed": len([a for a in enriched if a.get("stage") in ("失败", "离线")]),
            "callable_agents": callable_agents,
            "pending_pairs": len(self._pairs),
            "mcp_url": getattr(self.mcp_http, "url", ""),
        }

    def agents(self) -> list[dict[str, Any]]:
        """身份 + 通道合并后的视图，供 WebUI 展示。

        每次 `cfg_mod.reload()`：状态可能刚被别的进程改过。
        """
        store = IdentityStore()
        cfg = cfg_mod.reload()
        channels = {c["channel_id"]: c for c in store.channels(cfg)}
        from ..core.identity import CALLABLE, stage_meta

        out = []
        for item in store.identities(cfg):
            channel = channels.get(item.get("channel_id") or "", {})
            reason, next_step = stage_meta(item.get("stage", ""))
            out.append({
                **item,
                "callable": item.get("stage") == CALLABLE and not item.get("tool_only"),
                "reason": reason,
                "next_step": next_step,
                "platform": item.get("platform") or channel.get("platform", ""),
                "project": channel.get("project", ""),
                "session_ref": channel.get("session_ref", ""),
                "capabilities": channel.get("capabilities", []),
            })
        return out

    def pending_pairs(self) -> list[dict[str, Any]]:
        return list(self._pairs)

    def set_agents(self, agents: list[dict[str, Any]]) -> None:
        """由 W03 的身份层写入。这里只管持有与广播。"""
        self._agents = list(agents)
        self._bump()

    def set_pending(self, pairs: list[dict[str, Any]]) -> None:
        self._pairs = list(pairs)
        self._bump()

    # ---------------------------------------------------------------- 通话

    def _current_call(self) -> dict[str, Any] | None:
        call = self.calls.current
        return call.to_dict() if call is not None else None

    def dial(self, agent_id: str) -> tuple[int, dict[str, Any]]:
        """WebUI 拨号。与语音唤醒共用同一准入（W06）。"""
        result = self.calls.begin(agent_id, source="webui", cfg=cfg_mod.reload())
        if result.ok:
            # F05：切换身份后按各自配置创建/更新语音管线
            self.apply_voice(agent_id)
            self._bump()
        return result.code, result.to_dict()

    def hangup(self, *, reason: str = "user", call_id: str | None = None) -> tuple[int, dict[str, Any]]:
        """挂断：只结束语音交互，**不取消**宿主里的项目任务。"""
        # W08：挂断立即释放实时连接，不再上行
        if getattr(self, "realtime", None) is not None:
            try:
                self.realtime.close(reason=reason)
            except Exception as exc:  # noqa: BLE001
                _log.debug("关闭实时连接失败：%s", exc)
            self.realtime = None
        result = self.calls.hangup(reason=reason, call_id=call_id)
        self._bump()
        return result.code, result.to_dict()

    def set_listening(self, want: bool) -> tuple[int, dict[str, Any]]:
        """开/关监听。**这是唯一真正打开麦克风的入口。**"""
        self.listen_wanted = bool(want)
        # W11：把用户意图同步给设备看护，设备重连时才知道该不该恢复
        self.devices.note_user_pause(not want, wants_listen=bool(want))
        if want:
            self._start_audio_loop()
        else:
            self._stop_audio_loop()
        self.record.listening = self.listen_wanted
        if self._heartbeat is not None:
            self._heartbeat.record.listening = self.listen_wanted
        self._bump()
        return 200, {"ok": True, "listening": self.listen_wanted}

    def preview_tts(self, text: str, voice: str) -> tuple[int, dict[str, Any]]:
        """试听。W07 接真实管线；这里先给出明确占位而不是假装播放。"""
        return 501, {
            "error": "试听将在 W07 接通语音服务后可用",
            "text": text,
            "voice": voice,
        }

    def request_stop(self) -> tuple[int, dict[str, Any]]:
        self._stop_event.set()
        return 200, {"ok": True, "stopping": True}

    def request_restart(self) -> tuple[int, dict[str, Any]]:
        self._restart_event.set()
        return 200, {"ok": True, "restarting": True}

    def _start_audio_loop(self) -> None:
        """懒启动音频循环。失败只记原因，不阻断服务。"""
        from .audio_loop import AudioLoop

        if self.audio_loop is None:
            self.audio_loop = AudioLoop(self)
        ok, why = self.audio_loop.start()
        if not ok and why:
            _log.info("未启动音频循环：%s", why)

    def _stop_audio_loop(self) -> None:
        if self.audio_loop is not None:
            self.audio_loop.stop()

    def audio_loop_status(self) -> dict[str, Any]:
        if self.audio_loop is None:
            return {"running": False, "error": "", "detail": "尚未启动"}
        return self.audio_loop.status.to_dict()

    def _adapter_for_call(self, call: dict[str, Any]) -> Any:
        """给一次通话找适配器（F01：Hermes 固定通道）。"""
        return self._channel_for(str(call.get("agent_id") or ""))

    def verify_roundtrip(self, agent_id: str) -> dict[str, Any]:
        """真实往返验证（F01 第 3 条）。

        只有这里成功才允许把身份提升为「可通话」。
        判定标准是 Agent **独立生成**了倒序标记——回显、心跳、工具发现都不算。
        """
        channel = self._channel_for(agent_id)
        if channel is None:
            return {"ok": False, "kind": "no_channel",
                    "detail": "这个身份没有可用的 Hermes 通道（平台不是 hermes 或没绑定会话）"}
        return channel.verify_roundtrip()

    # ---------------------------------------------------------------- W05 唤醒与声纹

    def refresh_wake_table(self) -> dict[str, Any]:
        """从当前身份重建词表。失败保留旧版本。

        每次都读磁盘最新：身份可能刚被 MCP/CLI 改过，
        用缓存会把已可通话的身份当成「未就绪」。
        """
        from ..core.wake_routing import WakeRouter

        if self.wake is None:
            self.wake = WakeRouter(keywords_file=paths.data_dir() / "keywords.txt")
        self.reload_agents()
        plan = self.wake.apply(cfg_mod.reload(), tokens_file=_tokens_file())
        return plan.to_dict()

    def wake_table(self) -> dict[str, Any]:
        if self.wake is None:
            return {"words": [], "routes": {}, "generation": 0}
        return {
            "words": self.wake.words,
            "routes": self.wake.routes,
            "generation": self.wake.generation,
        }

    def wake_test(self, word: str) -> dict[str, Any]:
        """命中测试：只解析路由，**不拨号**。"""
        from ..core.wake_routing import WakeRouter

        if self.wake is None:
            self.wake = WakeRouter(keywords_file=paths.data_dir() / "keywords.txt")
        return self.wake.test(word, self.cfg_getter()).to_dict()

    def speaker_state(self) -> dict[str, Any]:
        """声纹状态。**先尝试加载真实模型**，避免空的 SpeakerGate(None) 长期顶替。"""
        return self._speaker_gate().state().to_dict()

    def set_speaker(self, *, enabled: bool | None = None, threshold: float | None = None) -> dict[str, Any]:
        """改声纹开关/阈值。**不写敏感数据**，只改策略。"""

        self._speaker_gate()
        if enabled is not None:
            self.speaker.set_enabled(bool(enabled))
            cfg_mod.save_partial("wake.voiceprint.enabled", bool(enabled))
        if threshold is not None:
            clamped = self.speaker.set_threshold(float(threshold))
            cfg_mod.save_partial("wake.voiceprint.threshold", clamped)
        cfg_mod.reload()
        return self.speaker_state()

    # ---------------------------------------------------------------- W11 音频质量

    def audio_state(self) -> dict[str, Any]:
        """音频能力与设备状态。未实现的选项在这里就是 `available=false`。"""
        return {
            "quality": self.quality.state(),
            "devices": self.devices.poll()["state"],
            "playback": {
                "muted": self.playback_guard.muted(),
                "mute_tail_sec": self.playback_guard.mute_tail,
            },
            "loop": self.audio_loop_status(),
            "listen_error": (self.audio_loop_status().get("error") or ""),
        }

    def set_audio_feature(self, name: str, value: bool) -> tuple[int, dict[str, Any]]:
        """开关某音频能力。未实现的拒绝。"""
        result = self.quality.set(name, value)
        if not result.get("ok"):
            return 400, result
        self._bump()
        return 200, result

    def device_policy(self, *, paused: bool | None = None) -> dict[str, Any]:
        """设备与监听策略。**用户手动暂停优先**：设备回来也不偷偷打开。"""
        if paused is not None:
            self.devices.note_user_pause(paused, wants_listen=self.listen_wanted)
            self.listen_wanted = bool(self.listen_wanted and not paused)
        polled = self.devices.poll()
        return {
            "devices": polled["state"],
            "change": polled["change"],
            "restore": polled["restore"],
            "lost": polled["lost"],
            "user_paused": self.devices.user_paused,
            "should_listen": self.devices.should_listen,
        }

    # ---------------------------------------------------------------- F05 语音服务

    def resolve_voice_for(self, agent_id: str = "") -> dict[str, Any]:
        """决定这次通话用哪个音色、哪套服务。

        优先级（F05 第 1 条：保留全局默认和身份覆盖）：
        1. 身份自己的 `voice_id`；
        2. 身份引用的 TTS 服务的 `voice`；
        3. 全局默认 TTS 服务的 `voice`；
        4. `tts.active_voice`（内置 provider）。
        """
        from ..core.voice_services import VoiceServiceRegistry

        registry = VoiceServiceRegistry()
        cfg = cfg_mod.reload()
        chosen = ""
        source = "global_default"
        service_id = ""

        if agent_id:
            identity = IdentityStore().by_id(agent_id, cfg)
            if identity is not None:
                own = str(identity.get("voice_id") or "").strip()
                if own:
                    return {"voice": own, "source": "identity", "service_id": ""}
                ref = str(identity.get("voice_service") or "").strip()
                if ref:
                    svc = registry.get(ref, cfg)
                    if svc is not None and svc.voice:
                        return {"voice": svc.voice, "source": "identity_service",
                                "service_id": svc.service_id}

        default = registry.default_for("tts", cfg)
        if default is not None and default.voice:
            chosen, source, service_id = default.voice, "default_service", default.service_id
        else:
            chosen = str(cfg.tts.active_voice or "")
        return {"voice": chosen, "source": source, "service_id": service_id}

    def apply_voice(self, agent_id: str = "") -> dict[str, Any]:
        """把解析出的音色装进播报管线。切换身份时调用。"""
        resolved = self.resolve_voice_for(agent_id)
        voice = resolved.get("voice") or ""
        setter = getattr(self.pipeline, "set_call_voice", None)
        if callable(setter):
            try:
                setter(voice)
            except Exception as exc:  # noqa: BLE001
                _log.debug("设置音色失败：%s", exc)
                return {**resolved, "applied": False, "error": str(exc)}
        return {**resolved, "applied": True}

    # ---------------------------------------------------------------- F04 声纹

    def _speaker_gate(self) -> Any:
        """取（必要时加载）声纹策略。

        F04 明确要求：状态页先访问也不能让空的 `SpeakerGate(None)` 长期
        顶替已加载的模型。所以这里优先加载真实模型，加载不到才降级为 None。
        """
        from ..core.speaker import SpeakerGate

        cfg = cfg_mod.reload()
        if self.speaker is None or getattr(self.speaker, "_voiceprint", None) is None:
            vp = self._load_voiceprint(cfg)
            gate = SpeakerGate(vp, enabled=bool(cfg.wake.voiceprint.enabled))
            gate.set_threshold(float(cfg.wake.voiceprint.threshold))
            self.speaker = gate
        return self.speaker

    def _load_voiceprint(self, cfg: Any) -> Any:
        """从模型目录加载声纹模型。失败返回 None 并记原因。"""
        try:
            import sherpa_onnx as so

            from ..audio.voiceprint import Voiceprint
            from ..doctor import MODEL_SPECS, model_root

            root = model_root(getattr(cfg.wake, "models_dir", None))
            model = root / MODEL_SPECS["speaker"][0]
            if not model.is_file():
                _log.info("没有声纹模型：%s", model)
                return None
            extractor = so.SpeakerEmbeddingExtractor(
                so.SpeakerEmbeddingExtractorConfig(model=str(model), num_threads=2)
            )
            return Voiceprint(extractor, path=paths.data_dir() / "voiceprint.json")
        except Exception as exc:  # noqa: BLE001
            _log.warning("加载声纹模型失败：%s", exc)
            return None

    def speaker_enroll_begin(self, *, needed: int = 3) -> tuple[int, dict[str, Any]]:
        """开始录入。**录入期间暂停唤醒**，结束后恢复此前状态。"""
        gate = self._speaker_gate()
        result = gate.begin_enroll(needed=needed)
        if not result.get("ok"):
            return 409, result
        # 记录原监听意图，录入期间暂停
        self._listen_before_enroll = self.listen_wanted
        if self.listen_wanted:
            self.set_listening(False)
        return 200, {**result, "paused_listen": bool(self._listen_before_enroll)}

    def speaker_enroll_sample(self) -> tuple[int, dict[str, Any]]:
        """录一段（约 3 秒）并提交。"""
        gate = self._speaker_gate()
        if not gate.enrolling:
            return 409, {"ok": False,
                         "error": "还没有开始录入。先调用 /api/speaker/enroll/begin",
                         "next_step": "在「唤醒与声纹」页点「开始录入」"}
        sample, err = self._capture_sample(seconds=3.0)
        if err:
            return 409, {"ok": False, "error": err}
        return 200, gate.add_sample(sample)

    def speaker_enroll_cancel(self) -> tuple[int, dict[str, Any]]:
        gate = self._speaker_gate()
        result = gate.cancel_enroll()
        self._restore_listen_after_enroll()
        return 200, result

    def speaker_verify_now(self) -> tuple[int, dict[str, Any]]:
        """录一段，验证是不是本人。**不拨号**。"""
        gate = self._speaker_gate()
        sample, err = self._capture_sample(seconds=3.0)
        if err:
            return 409, {"ok": False, "error": err}
        return 200, gate.verify(sample).to_dict()

    def speaker_remove(self) -> tuple[int, dict[str, Any]]:
        """删除声纹：清文件 + 清内存引用。"""
        gate = self._speaker_gate()
        result = gate.remove()
        self.speaker = None
        self._bump()
        return (200 if result.get("ok") else 500), result

    def _restore_listen_after_enroll(self) -> None:
        want = getattr(self, "_listen_before_enroll", False)
        if want and not self.listen_wanted:
            self.set_listening(True)
        self._listen_before_enroll = False

    def _capture_sample(self, *, seconds: float = 3.0) -> tuple[Any, str]:
        """从真实麦克风录一段。失败返回 (None, 原因)。"""
        try:
            import numpy as np

            from ..audio.input import AudioInput

            cfg = cfg_mod.reload()
            mic = AudioInput(device=cfg.audio.input_device)
            want = int(seconds * getattr(mic, "sr", 16000))
            chunks = []
            got = 0
            with mic:
                while got < want:
                    chunk = mic.read(timeout=0.5)
                    if chunk is None:
                        continue
                    chunks.append(chunk)
                    got += len(chunk)
            if not chunks:
                return None, "没有采集到音频"
            return np.concatenate(chunks)[:want], ""
        except Exception as exc:  # noqa: BLE001
            _log.warning("采集样本失败：%s", exc)
            return None, f"麦克风采集失败：{exc}"

    # ---------------------------------------------------------------- W08 实时语音

    def realtime_state(self) -> dict[str, Any]:
        """当前实时服务与能力结论。"""
        from ..realtime.session import resolve_realtime

        return resolve_realtime()

    def start_realtime(self) -> tuple[int, dict[str, Any]]:
        """为当前通话建立实时连接。挂断时由 hangup 关闭。"""
        from ..core.voice_services import VoiceServiceRegistry
        from ..realtime.session import BRIDGE_UNKNOWN, RealtimeSession, probe_bridge_support

        call = self.calls.current
        if call is None:
            return 409, {"error": "没有进行中的通话",
                         "next_step": "先拨号建立通话，再启用实时模式。"}
        registry = VoiceServiceRegistry()
        service = registry.default_for("realtime")
        if service is None:
            return 409, {"error": "没有配置实时语音服务",
                         "next_step": "继续用分段识别路径即可。"}
        if not service.enabled:
            return 409, {"error": "实时服务已停用",
                         "next_step": "在「语音模型 → 实时语音」里启用，或继续用分段路径。"}

        bridge = probe_bridge_support(service).detail.get("bridge", BRIDGE_UNKNOWN)
        secret = registry.credentials.get(service.credential_ref) if service.credential_ref else ""
        session = RealtimeSession(
            service, secret=secret, call_id=call.call_id,
            agent_id=call.agent_id, bridge=bridge,
        )
        result = session.start()
        if not result.ok:
            return 502, result.to_dict()
        self.realtime = session
        payload = result.to_dict()
        call.realtime = True
        self._bump()
        return 200, payload

    def stop_realtime(self, *, reason: str = "user") -> tuple[int, dict[str, Any]]:
        session = getattr(self, "realtime", None)
        if session is None:
            return 200, {"ok": True, "closed": False, "detail": "没有实时连接"}
        result = session.close(reason=reason)
        self.realtime = None
        return 200, result.to_dict()

    # ---------------------------------------------------------------- MCP 契约
    # 这些方法由 MCP 工具调用。**只操作单个身份**，拿不到管理权限。

    def register_from_skill(
        self,
        *,
        agent_id: str,
        name: str = "",
        platform: str = "",
        project: str = "",
        session_ref: str = "",
        wake_words: list[str] | None = None,
        voice_id: str = "",
    ) -> dict[str, Any]:
        """Skill 登记的落库入口（W03）。

        顺序很重要，决定阶段停在哪：
        1. 有「平台 + 会话」才建通道；只有项目路径**不足以**绑定（任务卡明确要求）。
        2. 拿到会话 → 进「验证中」；等真实往返成功才由 `mark_verified()` 提升为可通话。
        3. 只有工具、没有会话 → 停在「待绑定」，绝不冒充可通话。
        """
        store = IdentityStore()
        channel_id = ""
        if platform and session_ref:
            channel = store.upsert_channel({
                "platform": platform,
                "project": project,
                "session_ref": session_ref,
            })
            channel_id = channel["channel_id"]

        identity = store.upsert_identity({
            "agent_id": agent_id,
            "name": name,
            "platform": platform,
            "channel_id": channel_id,
            "wake_words": wake_words or [],
            "voice_id": voice_id,
        })

        # 推进阶段：**只前进不后退**。
        # 重连（xmg_register 第二次调用）绝不能把已验证的「可通话」打回「待授权」，
        # 否则用户每次重连都要重新验证，已验证的身份会被悄悄降级。
        current = store.by_id(agent_id) or {}
        current_stage = str(current.get("stage") or "")
        # 停用/失败等终态需要用户显式操作，重连不动它们
        if current_stage in ("停用", "失败", "过期", "仅工具"):
            return dict(current)

        if channel_id and session_ref:
            wanted = "验证中"
        elif platform:
            wanted = "待连接"
        else:
            wanted = "待授权"

        from ..core.identity import STAGES

        if current_stage in STAGES and STAGES.index(current_stage) >= STAGES.index(wanted):
            # 已经是更靠后的阶段（例如可通话）就别降级
            stage = current_stage
        else:
            stage = wanted
        identity = store.set_stage(agent_id, stage)

        self._agents = store.identities()
        self._bump()
        return dict(identity)

    def mark_verified(self, agent_id: str) -> dict[str, Any]:
        """真实往返成功后调用。这是**唯一**把身份提升为可通话的入口。"""
        store = IdentityStore()
        channel = store.channel_of(agent_id)
        if channel is None or not channel.get("session_ref"):
            raise ValueError("还没有绑定原生会话，不能标记为可通话")
        identity = store.set_stage(agent_id, "可通话")
        self.reload_agents()
        # F01 第 3 条：成功后「进入可通话**并刷新词表**」。
        # 顺序必须是先提升再刷表——早先由调用方在提升前刷新，
        # 那时身份还不是可通话，词表算出来是空的。
        try:
            plan = self.refresh_wake_table()
            if not plan.get("ok"):
                _log.info("提升后可通话身份但词表未建成：%s", plan.get("error"))
        except Exception as exc:  # noqa: BLE001
            _log.warning("提升后刷新词表失败：%s", exc)
        # 词表从空变成可用时，自动开监听（F01 第 4 条）
        if self.listen_wanted and not self.audio_loop_running():
            self._start_audio_loop()
        self._bump()
        return dict(identity)

    def audio_loop_running(self) -> bool:
        loop = getattr(self, "audio_loop", None)
        return bool(loop is not None and loop.running)

    def reload_agents(self) -> list[dict[str, Any]]:
        """从磁盘重读身份。

        必须 `cfg_mod.reload()`：`cfg_mod.get()` 返回的是**本进程缓存的** Config，
        MCP 工具、CLI 或其他进程刚改过的文件它看不见。早先版本漏了这一步，
        导致「磁盘已可通话、服务仍显示验证中」——外部改动永远不生效。
        """
        self._agents = IdentityStore().identities(cfg_mod.reload())
        return list(self._agents)

    def agent_profile(self, agent_id: str) -> dict[str, Any] | None:
        cfg = cfg_mod.reload()
        found = IdentityStore().by_id(agent_id, cfg)
        if found is None:
            return None
        channel = IdentityStore().channel_of(agent_id, cfg)
        return {**found, "channel": channel or {}}

    def update_agent_profile(self, agent_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        found = IdentityStore().by_id(agent_id, cfg_mod.reload())
        if found is None:
            return {"error": f"未知身份：{agent_id}"}
        updated = IdentityStore().upsert_identity({**found, **patch, "agent_id": agent_id})
        self.reload_agents()
        self._bump()
        return dict(updated)

    def agent_status(self, agent_id: str) -> dict[str, Any]:
        store = IdentityStore()
        cfg = cfg_mod.reload()
        found = store.by_id(agent_id, cfg)
        if found is None:
            return {"error": f"未知身份：{agent_id}"}
        channel = store.channel_of(agent_id, cfg) or {}
        from ..core.identity import CALLABLE, stage_meta

        reason, next_step = stage_meta(found.get("stage", ""))
        call = self._current_call()
        mine = call and call.get("agent_id") == agent_id
        return {
            "stage": found.get("stage"),
            "callable": found.get("stage") == CALLABLE,
            "reason": reason,
            "next_step": next_step,
            "platform": found.get("platform", ""),
            "project": channel.get("project", ""),
            "session_ref": channel.get("session_ref", ""),
            "wake_words": found.get("wake_words", []),
            "voice_id": found.get("voice_id", ""),
            "last_seen": found.get("last_seen", 0.0),
            "in_call": bool(mine),
            "call_id": call.get("call_id") if mine else "",
            "turn": call.get("turn") if mine else 0,
        }

    def accept_reply(
        self,
        *,
        agent_id: str,
        call_id: str,
        turn_id: str,
        text: str = "",
        speech_text: str = "",
        done: bool = True,
    ) -> dict[str, Any]:
        """接收 Agent 回传。归属与轮次校验在 CallManager 里（W06）。"""
        result = self.calls.accept_reply(
            agent_id=agent_id, call_id=call_id, turn_id=turn_id,
            text=text, speech_text=speech_text, done=done,
        )
        if result.ok:
            self._bump()
        payload = result.to_dict()
        # 兼容旧字段：MCP 侧读 accepted / reason
        payload.setdefault("accepted", False)
        return payload

    def speak_for_agent(self, agent_id: str, text: str) -> dict[str, Any]:
        """让网关用**这个身份的音色**播报一句（F01 第 5 条：接通授权播报工具）。"""
        if not text.strip():
            return {"ok": False, "agent_id": agent_id, "detail": "文本为空"}
        identity = IdentityStore().by_id(agent_id)
        if identity is None:
            return {"ok": False, "agent_id": agent_id, "detail": f"未知身份：{agent_id}"}
        voice = self.resolve_voice_for(agent_id).get("voice") or ""
        try:
            setter = getattr(self.pipeline, "set_call_voice", None)
            if callable(setter) and voice:
                setter(voice)
            # 先挡住「自己念的话又被当成用户输入」
            self.playback_guard.note_speaking(max(0.8, len(text) / 6.0))
            self.pipeline.say(text)
            self.playback_guard.note_finished(text)
        except Exception as exc:  # noqa: BLE001
            _log.warning("播报失败：%s", exc)
            return {"ok": False, "agent_id": agent_id, "detail": f"播报失败：{exc}"}
        return {"ok": True, "agent_id": agent_id, "voice": voice, "text": text[:200]}

    def detach_agent(self, agent_id: str) -> dict[str, Any]:
        current = self.calls.current
        if current is not None and current.agent_id == agent_id:
            self.calls.hangup(reason="binding_lost")
        IdentityStore().remove(agent_id)
        self.reload_agents()
        self._bump()
        return {"ok": True, "detached": agent_id}

    # ---------------------------------------------------------------- 订阅

    def subscribe(self) -> Any:
        import queue

        channel: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=32)
        with self._sub_lock:
            self._subscribers.append(channel)
        return channel

    def unsubscribe(self, channel: Any) -> None:
        with self._sub_lock:
            try:
                self._subscribers.remove(channel)
            except ValueError:
                return

    def _bump(self) -> None:
        """状态变了就推一份给所有订阅者。"""
        try:
            snapshot = self.state()
        except Exception as exc:  # noqa: BLE001
            _log.debug("状态快照失败：%s", exc)
            return
        with self._sub_lock:
            channels = list(self._subscribers)
        for channel in channels:
            try:
                channel.put_nowait(snapshot)
            except Exception:  # noqa: BLE001 - 慢客户端丢最旧
                try:
                    channel.get_nowait()
                    channel.put_nowait(snapshot)
                except Exception:  # noqa: BLE001
                    pass

    # ---------------------------------------------------------------- 循环

    def wait(self) -> int:
        """阻塞到收到停止/重启信号。"""
        while not self._stop_event.is_set():
            if self._restart_event.is_set():
                _log.info("收到重启请求")
                return 75  # EX_TEMPFAIL：CLI 据此重启
            self._stop_event.wait(0.25)
        return 0


def _phase(call: Any, wanted: bool, loop: dict[str, Any]) -> str:
    """当前真实相位。**听不了就说听不了**，不能显示「待唤醒」骗人。"""
    if call:
        return "通话中"
    if not wanted:
        return "已暂停"
    if loop.get("running"):
        return "待唤醒"
    err = str(loop.get("error") or "")
    if err:
        return "监听失败"
    return "正在启动"


class _NoopPlayer:
    """惰性播放器：真正出声的 `SoundDevicePlayer` 只在**第一次播放时**创建。

    为什么必须惰性：PortAudio 的初始化/关闭不是线程安全的，测试里
    每个用例都造一个 `GatewayService` 会在多线程下直接 segfault
    （实测 `Fatal Python error: Segmentation fault`）。
    状态更新不依赖声卡，播放时才碰设备。

    `XMG_AUDIO_OUTPUT=0` 可彻底关闭真实输出（测试与无声环境用）。
    """

    def __init__(self, *, out: Any = None) -> None:
        self._out = out
        self._playing = False
        self._real: Any = None
        self._disabled = os.environ.get("XMG_AUDIO_OUTPUT", "1") == "0"

    def _ensure_real(self) -> Any:
        if self._disabled or self._real is not None:
            return self._real
        try:
            from ..audio.player import SoundDevicePlayer

            self._real = SoundDevicePlayer()
        except Exception as exc:  # noqa: BLE001 - 没声卡也能跑
            _log.info("未启用真实音频输出（%s），播报只更新状态", exc)
            self._disabled = True
        return self._real

    def feed(self, chunk: Any) -> None:
        self._playing = True
        real = self._ensure_real()
        if real is not None:
            real.feed(chunk)

    def finish(self) -> None:
        if self._real is not None:
            self._real.finish()
        self._playing = False

    def stop(self) -> None:
        if self._real is not None:
            self._real.stop()
        self._playing = False

    @property
    def playing(self) -> bool:
        return bool(self._real.playing) if self._real is not None else self._playing

    def close(self) -> None:
        closer = getattr(self._real, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception as exc:  # noqa: BLE001
                _log.debug("关闭播放器失败：%s", exc)
        self._real = None


def _tokens_file() -> Any:
    """定位 KWS 的 tokens.txt（用于拼音层校验）。找不到就返回 None。"""
    from ..doctor import MODEL_SPECS
    from ..platform import paths

    root = paths.data_dir() / "models"
    import os

    env = os.environ.get("XMG_MODELS_DIR")
    if env:
        root = __import__("pathlib").Path(env).expanduser()
    candidate = root / MODEL_SPECS["kws"][0]
    return candidate if candidate.is_file() else None


def run_service(*, port: int | None = None, listen: bool = True, take_over: bool = False) -> int:
    """`xmg serve` 入口。"""
    cfg_mod.get()
    service = GatewayService(listen=listen)

    def _on_signal(signum: int, _frame: Any) -> None:
        _log.info("收到信号 %d，准备退出", signum)
        service._stop_event.set()

    prev = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            prev[sig] = signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass

    ok, detail = service.boot(take_over=take_over, port=port)
    if not ok:
        print(f"启动失败：{detail}")
        return 1
    print(f"服务已启动：{detail}")
    print(f"实例：{service.instance_id}")
    try:
        return service.wait()
    finally:
        for sig, handler in prev.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
        service.shutdown()


def stop_service() -> tuple[bool, str]:
    """`xmg stop`：请现有实例退出。"""
    record = read_record()
    if record is None:
        return False, "没有实例记录"
    if not terminate_pid(record.pid):
        return False, f"无法停止 pid {record.pid}"
    return True, f"已停止 pid {record.pid}"


def status_text() -> str:
    """`xmg status`：人看的当前状态。"""
    record = find_live_instance()
    if record is None:
        stale = read_record()
        if stale is not None:
            return (
                f"服务未运行。发现残留记录：pid {stale.pid}、端口 {stale.port}。\n"
                "用 `xmg start` 启动（会自动接管残留锁）。"
            )
        return "服务未运行。用 `xmg start` 启动。"
    lines = [
        "服务运行中",
        f"  实例    : {record.instance}",
        f"  pid     : {record.pid}",
        f"  地址    : {record.base_url}",
        f"  版本    : {record.version}",
        f"  监听    : {'开' if record.listening else '关'}",
        f"  Agent   : {record.agents}",
        f"  数据目录: {paths.data_dir()}",
    ]
    return "\n".join(lines)
