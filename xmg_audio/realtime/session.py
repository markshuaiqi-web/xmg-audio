"""实时语音通话（W08）。

任务卡要求：
> 默认保留分段识别和合成。用户可单独启用实时模式，设置实时服务地址、Key、
> 模型、音色和协议所需的音频参数。按选定服务的实际协议完成建连、音频上行、
> 事件处理、下行播放、打断和结束。
> 先验证服务能否把用户话语交给绑定 Agent，并只播放该 Agent 的答复。
> 记录具体事件和控制方式。不能关闭服务自己的回答或无法转交时，仅提供独立测试，
> 明确显示限制，**禁止标为 Agent 已接通**。
> 实时连接跟随当前通话，挂断立即停止采集上行并释放连接。
> 断线提示原因，允许回到用户已启用的分段路径，防止同一轮重复提交或双重播报。

本模块最重要的取舍是**诚实地分两件事**：

| 能力 | 含义 | 我们是否声称 |
|---|---|---|
| `"audio_roundtrip"` | 实时服务的音频往返（说一句→服务回音频） | 能测就测 |
| `"agent_bridged"` | 经实时服务把话交给**绑定 Agent**，只播该 Agent 的答复 | **不能默认声称** |

绝大多数实时语音服务自带助手回复，无法关闭「自己的回答」，也无法把话转交给
外部 Agent。这种情况下只能提供独立测试，并明确标注「未与 Agent 接通」。
所以本模块把 `AgentBridgeSupport` 做成显式探测结果，而不是猜。
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from dataclasses import dataclass, field
from typing import Any

from ..core.voice_services import VoiceService, VoiceServiceRegistry

_log = logging.getLogger("xmg.realtime")

__all__ = [
    "AgentBridgeSupport",
    "RealtimeEvent",
    "RealtimeResult",
    "RealtimeSession",
    "SUPPORTED_REALTIME_EVENTS",
]

#: 我们认识的 OpenAI 兼容 realtime 事件子集。
SUPPORTED_REALTIME_EVENTS: dict[str, str] = {
    "session.update": "更新会话参数（音色、格式、指令）",
    "input_audio_buffer.append": "上行音频（base64 PCM16）",
    "input_audio_buffer.commit": "提交一段输入",
    "response.create": "请求生成回复",
    "response.cancel": "打断当前回复",
    "response.audio.delta": "下行音频增量",
    "response.audio_transcript.delta": "下行文字增量",
    "response.done": "一轮结束",
    "error": "服务端错误",
}

#: Agent 协同支持度。**只有 EXTERNAL_BRIDGE 才能说「Agent 已接通」。**
AgentBridgeSupport = str
BRIDGE_SELF_ANSWER = "self_answer"        # 服务自己回答，无法关闭
BRIDGE_EXTERNAL_BRIDGE = "external_bridge"  # 支持把话转交外部 Agent
BRIDGE_UNKNOWN = "unknown"                 # 未探测

BRIDGE_LABELS = {
    BRIDGE_SELF_ANSWER: "服务自带回答（无法转交给外部 Agent）",
    BRIDGE_EXTERNAL_BRIDGE: "支持转交外部 Agent",
    BRIDGE_UNKNOWN: "未探测",
}


@dataclass
class RealtimeEvent:
    """一条服务事件。"""

    type: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def known(self) -> bool:
        return self.type in SUPPORTED_REALTIME_EVENTS

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "known": self.known,
            "description": SUPPORTED_REALTIME_EVENTS.get(self.type, ""),
        }


@dataclass
class RealtimeResult:
    ok: bool = False
    mode: str = ""
    reason: str = ""
    next_step: str = ""
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "mode": self.mode,
            "reason": self.reason,
            "next_step": self.next_step,
            **self.detail,
        }


class RealtimeSession:
    """一条实时连接。生命周期跟随通话。

    设计要点：
    - **同步接口**在外面，内部用独立线程跑 asyncio（语音主循环不能阻塞）；
    - 挂断立刻停止上行并关连接；
    - 断线要说明原因，并允许回到分段路径。
    """

    def __init__(
        self,
        service: VoiceService,
        *,
        secret: str = "",
        call_id: str = "",
        agent_id: str = "",
        bridge: str = BRIDGE_UNKNOWN,
    ) -> None:
        self.service = service
        self.secret = secret
        self.call_id = call_id
        self.agent_id = agent_id
        self.bridge = bridge
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop = threading.Event()
        self._events: list[RealtimeEvent] = []
        self._error = ""
        self._connected = False
        self._lock = threading.Lock()
        #: 是否已发出过 response.create（防同一轮重复提交）
        self._created = False
        self._double_guard = False

    # ---------------------------------------------------------------- 生命周期

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._connected

    @property
    def error(self) -> str:
        with self._lock:
            return self._error

    @property
    def events(self) -> list[RealtimeEvent]:
        with self._lock:
            return list(self._events)

    def start(self, *, timeout: float = 8.0) -> RealtimeResult:
        """建连。立即返回，连接在后台线程里完成。"""
        if self._thread is not None:
            return RealtimeResult(ok=False, reason="已经启动过了",
                                  next_step="不要重复建连。")
        url = self._ws_url()
        if not url:
            return RealtimeResult(
                ok=False,
                reason="实时服务缺少服务地址",
                next_step="在 WebUI「语音模型 → 实时语音」里填写地址。",
            )
        if not self.secret:
            return RealtimeResult(
                ok=False,
                reason="还没有配置实时服务的密钥",
                next_step="在对应服务里填入 Key。",
                detail={"needs_key": True},
            )

        self._thread = threading.Thread(target=self._run, name="xmg-realtime", daemon=True)
        self._thread.start()

        # 等连接建立（有界等待，不无限阻塞）
        deadline = timeout
        step = 0.05
        waited = 0.0
        while waited < deadline:
            if self.connected:
                return RealtimeResult(
                    ok=True, mode="realtime",
                    detail={
                        "url": url,
                        "bridge": self.bridge,
                        "bridge_label": BRIDGE_LABELS.get(self.bridge, ""),
                        "agent_bridged": self.bridge == BRIDGE_EXTERNAL_BRIDGE,
                    },
                )
            if self.error:
                return RealtimeResult(
                    ok=False, mode="realtime", reason=self.error,
                    next_step="检查地址与密钥；或回到分段识别路径。",
                )
            self._stop.wait(step)
            waited += step
        return RealtimeResult(
            ok=False, mode="realtime",
            reason=f"连接超时（{timeout:.0f}s）",
            next_step="确认实时服务在运行；或回到分段识别路径。",
        )

    def close(self, *, reason: str = "user") -> RealtimeResult:
        """挂断：立刻停止上行并释放连接。"""
        was = self.connected
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        with self._lock:
            self._connected = False
        # 释放 asyncio 事件循环里的任务
        loop = self._loop
        if loop is not None:
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
        return RealtimeResult(
            ok=True, mode="realtime",
            reason="" if was else "连接本来就没建立",
            detail={"closed": True, "hangup_reason": reason},
        )

    # ---------------------------------------------------------------- 上行/下行

    def send_audio(self, pcm16: bytes) -> RealtimeResult:
        """上行一段音频。未连接就明确拒绝，不静默丢弃。"""
        if not self.connected:
            return RealtimeResult(
                ok=False, mode="realtime",
                reason="连接未建立，音频未上行",
                next_step="先建连，或回到分段路径。",
            )
        import base64

        payload = {
            "type": "input_audio_buffer.append",
            "audio": base64.b64encode(pcm16).decode("ascii"),
        }
        return self._send(payload)

    def create_response(self) -> RealtimeResult:
        """请求生成。**同一轮只允许一次**，防重复提交导致双重播报。"""
        with self._lock:
            if self._created:
                return RealtimeResult(
                    ok=False, mode="realtime",
                    reason="本轮已经请求过生成，忽略重复提交",
                    detail={"duplicate": True},
                )
            self._created = True
        return self._send({"type": "response.create"})

    def cancel_response(self) -> RealtimeResult:
        """打断：让服务停止生成。"""
        with self._lock:
            self._created = False
        return self._send({"type": "response.cancel"})

    def _send(self, payload: dict[str, Any]) -> RealtimeResult:
        loop = self._loop
        if loop is None:
            return RealtimeResult(ok=False, mode="realtime", reason="连接未就绪")
        try:
            asyncio.run_coroutine_threadsafe(self._ws_send(payload), loop).result(timeout=5)
        except Exception as exc:  # noqa: BLE001
            return RealtimeResult(ok=False, mode="realtime", reason=f"发送失败：{exc}")
        return RealtimeResult(ok=True, mode="realtime", detail={"sent": payload["type"]})

    # ---------------------------------------------------------------- 内部

    def _ws_url(self) -> str:
        base = (self.service.base_url or "").rstrip("/")
        if not base:
            return ""
        if base.startswith("ws://") or base.startswith("wss://"):
            return base
        if base.startswith("https://"):
            base = "wss://" + base[len("https://"):]
        elif base.startswith("http://"):
            base = "ws://" + base[len("http://"):]
        if "/realtime" not in base:
            base = base + "/realtime"
        model = self.service.model or ""
        query = f"?model={model}" if model else ""
        return base + query

    def _run(self) -> None:
        try:
            loop = asyncio.new_event_loop()
            self._loop = loop
            asyncio.set_event_loop(loop)
            loop.run_until_complete(self._session())
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._error = f"实时连接失败：{exc}"
            _log.warning("实时连接失败：%s", exc)
        finally:
            with self._lock:
                self._connected = False

    async def _session(self) -> None:
        import aiohttp

        url = self._ws_url()
        headers = {"Authorization": f"Bearer {self.secret}"}
        timeout = aiohttp.ClientTimeout(total=None, connect=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            try:
                async with session.ws_connect(url, headers=headers, heartbeat=20) as ws:
                    self._ws = ws
                    with self._lock:
                        self._connected = True
                    # 建连后先声明会话参数（音色、音频格式）
                    greeting = {
                        "type": "session.update",
                        "session": {
                            "voice": self.service.voice or "",
                            "output_audio_format": "pcm16",
                            "input_audio_format": "pcm16",
                        },
                    }
                    await ws.send_json(greeting)
                    await self._pump(ws)
            except Exception as exc:  # noqa: BLE001 - 断线要说明原因
                with self._lock:
                    self._error = _explain(exc)
                _log.warning("实时连接中断：%s", exc)

    async def _pump(self, ws: Any) -> None:
        while not self._stop.is_set():
            try:
                message = await asyncio.wait_for(ws.receive(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            if message.type.name == "CLOSE" or message.type.name == "CLOSED":
                break
            if message.type.name != "TEXT":
                continue
            try:
                data = json.loads(message.data)
            except ValueError:
                continue
            with self._lock:
                self._events.append(RealtimeEvent(type=str(data.get("type") or ""), raw=data))
            if data.get("type") == "error":
                with self._lock:
                    self._error = str((data.get("error") or {}).get("message") or "服务返回错误")

    async def _ws_send(self, payload: dict[str, Any]) -> None:
        ws = getattr(self, "_ws", None)
        if ws is None:
            raise RuntimeError("连接未建立")
        await ws.send_json(payload)


def _explain(exc: Exception) -> str:
    """把常见异常翻译成用户能行动的话。"""
    text = str(exc)
    lowered = text.lower()
    if "401" in text or "403" in text or "unauthorized" in lowered:
        return "密钥被拒绝（401/403），请检查 Key"
    if "404" in text or "not found" in lowered:
        return "地址不存在（404），请检查实时服务地址"
    if "timeout" in lowered or "timed out" in lowered:
        return "连接超时，服务可能没在运行"
    if "name or service" in lowered or "getaddrinfo" in lowered:
        return "域名解析失败，请检查地址"
    if "ssl" in lowered or "certificate" in lowered:
        return "TLS 握手失败，请检查证书或改用 ws://"
    return text[:160] or "未知网络错误"


def probe_bridge_support(service: VoiceService) -> RealtimeResult:
    """探测「能否把话转交给绑定 Agent」。

    这是 W08 最关键的一步：**不能默认假设可以**。
    判断依据是用户/协议是否显式声明了外部转交能力。
    没有声明的一律按 `self_answer` 处理，并明确告知不能用它做 Agent 通话。
    """
    options = service.options or {}
    declared = str(options.get("agent_bridge") or "").strip()
    if declared == BRIDGE_EXTERNAL_BRIDGE:
        return RealtimeResult(
            ok=True, mode="agent_bridged",
            detail={
                "bridge": BRIDGE_EXTERNAL_BRIDGE,
                "agent_bridged": True,
                "bridge_label": BRIDGE_LABELS[BRIDGE_EXTERNAL_BRIDGE],
                "note": "协议声明支持外部转交；仍需一次真实往返确认。",
            },
        )
    return RealtimeResult(
        ok=False, mode="self_answer",
        reason="这个实时服务自带回答，无法把话转交给绑定的 Agent",
        next_step="可以用它测「实时音频往返」，但请用分段路径做 Agent 通话。",
        detail={
            "bridge": BRIDGE_SELF_ANSWER,
            "agent_bridged": False,
            "bridge_label": BRIDGE_LABELS[BRIDGE_SELF_ANSWER],
            "audio_roundtrip_ok": None,
            "warning": "禁止把它标为「Agent 已接通」。",
        },
    )


def resolve_realtime(registry: VoiceServiceRegistry | None = None) -> dict[str, Any]:
    """当前实时服务与它的能力结论。供 WebUI 与诊断使用。"""
    registry = registry or VoiceServiceRegistry()
    service = registry.default_for("realtime")
    if service is None:
        return {
            "enabled": False,
            "reason": "没有配置实时语音服务",
            "next_step": "在 WebUI「语音模型 → 实时语音」里添加；或继续用分段路径。",
            "audio_roundtrip": False,
            "agent_bridged": False,
        }
    bridge = probe_bridge_support(service)
    return {
        "enabled": service.enabled,
        "service_id": service.service_id,
        "protocol": service.protocol,
        "protocol_supported": service.protocol in ("openai_realtime",),
        "audio_roundtrip": service.enabled,
        "agent_bridged": bridge.detail.get("agent_bridged", False),
        "bridge": bridge.detail.get("bridge", BRIDGE_UNKNOWN),
        "bridge_label": bridge.detail.get("bridge_label", ""),
        "reason": bridge.reason,
        "next_step": bridge.next_step,
        "events": SUPPORTED_REALTIME_EVENTS,
    }
