"""全局单通话与原生会话路由（W06）。

任务卡的核心约束：

> 语音唤醒和 WebUI 的「通话」按钮共用同一拨号入口。
> 同一时刻只有一通电话。通话中其他唤醒词不切换、不排队、不转发给另一位。
> 每次通话分配 `call_id`，每轮分配 `turn_id`，校验回复来源、顺序与归属，
> 丢弃重复、过期、已挂断的音频和事件。
> 「停」只停止当前播报，保留通话。「挂断」…结束本次通话。
> 挂断清空音频队列并回到待唤醒，**不取消 Agent 正在执行的项目任务**。

> 原始转写送入固定会话，Agent 在正常回复时结合上下文纠错，可返回简短的
> `speech_text`。完整文字留在原生会话。缺少口播字段时清理 Markdown、
> 长代码和链接再播报。避免重复读增量与最终结果。

设计要点：

1. **唯一准入**：`CallManager.begin()` 是唯一入口，语音与 WebUI 都走它。
   进不来就说明原因，绝不排队。
2. **归属校验**：每条回复要过 `call_id` + `turn_id` + `agent_id` 三关。
   任何一关不符就丢弃，并说明是哪一关。
3. **挂断不清任务**：挂断只清音频队列与订阅，标记任务为「仍在后台」。
4. **口播文本降级**：没给 `speech_text` 时自动清洗，避免把代码/链接念出来。
"""
from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from .identity import CALLABLE, IdentityStore

_log = logging.getLogger("xmg.core.call")

__all__ = [
    "CallManager",
    "CallResult",
    "CallSession",
    "clean_speech_text",
    "HangupReason",
]

#: 挂断原因。与「停」区分开，也用于界面文案与诊断。
HangupReason = str
HANGUP_REASONS = {
    "user": "用户挂断",
    "voice": "语音挂断",
    "webui": "WebUI 挂断",
    "timeout": "空闲超时",
    "binding_lost": "绑定失效",
    "window_closed": "目标窗口关闭",
    "shutdown": "服务退出",
}

#: 口播清洗上限。念太长的代码/链接没有意义。
MAX_SPEECH_CHARS = 240

#: 需要从口播里剔除的片段。
_CODE_BLOCK = re.compile(r"```.*?```", re.S)
_INLINE_CODE = re.compile(r"`([^`]*)`")
_URL = re.compile(r"https?://\S+")
_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_MD_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*", re.M)
_MD_BULLET = re.compile(r"^\s*[-*+]\s+", re.M)
_MD_EMPHASIS = re.compile(r"(\*\*|__|\*|_)(.+?)\1")
_MD_TABLE = re.compile(r"^\s*\|.*\|\s*$", re.M)
_HTML_TAG = re.compile(r"<[^>]{1,80}>")
_SPACE_RUN = re.compile(r"[ \t]{2,}")


def clean_speech_text(text: str, *, limit: int = MAX_SPEECH_CHARS) -> str:
    """把 Markdown / 代码 / 链接清成能念的口语。

    Agent 返回 `speech_text` 时直接用它的；没给才走这里。
    清洗顺序按「先去掉大块、再收拾碎片」：代码块 → 行内代码 → 链接 →
    标题/列表标记 → 强调符号 → 表格 → HTML → 压缩空白。
    """
    if not text:
        return ""
    out = str(text)
    out = _CODE_BLOCK.sub("（代码略）", out)
    out = _MD_LINK.sub(r"\1", out)
    out = _URL.sub("", out)
    out = _INLINE_CODE.sub(r"\1", out)
    out = _MD_HEADING.sub("", out)
    out = _MD_BULLET.sub("", out)
    out = _MD_TABLE.sub("", out)
    out = _MD_EMPHASIS.sub(r"\2", out)
    out = _HTML_TAG.sub("", out)
    out = _SPACE_RUN.sub(" ", out)
    out = "\n".join(line.strip() for line in out.splitlines() if line.strip())
    out = out.strip()
    if len(out) > limit:
        # 在句末截断，避免念到一半
        cut = out[:limit]
        for mark in ("。", "！", "？", ".", "!", "?"):
            pos = cut.rfind(mark)
            if pos >= limit // 2:
                return cut[: pos + 1]
        return cut.rstrip() + "…"
    return out


@dataclass
class CallResult:
    """通用结果信封。`ok=False` 时 `reason` 与 `next_step` 说明怎么处理。"""

    ok: bool = False
    code: int = 200
    reason: str = ""
    next_step: str = ""
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "next_step": self.next_step,
            **self.payload,
        }


@dataclass
class CallSession:
    """一次通话。持有归属信息与逐轮状态。"""

    call_id: str
    agent_id: str
    agent_name: str
    channel_id: str = ""
    session_ref: str = ""
    project: str = ""
    voice_id: str = ""
    source: str = "voice"  # voice / webui
    started_at: float = 0.0
    wake_generation: int = 0
    #: 当前轮
    turn: int = 0
    turn_id: str = ""
    #: 已接受的轮次（防重复回传）
    accepted_turns: list[str] = field(default_factory=list)
    #: 挂断后的迟到回复会被这里吞掉
    closed: bool = False
    #: 后台任务仍在跑（挂断不清除）
    task_running: bool = False

    def next_turn(self) -> str:
        self.turn += 1
        self.turn_id = f"{self.call_id}:{self.turn}"
        return self.turn_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "agent_id": self.agent_id,
            "agent_name": self.agent_name,
            "channel_id": self.channel_id,
            "session_ref": self.session_ref,
            "project": self.project,
            "voice_id": self.voice_id,
            "source": self.source,
            "started_at": self.started_at,
            "duration": round(time.time() - self.started_at, 1) if self.started_at else 0.0,
            "turn": self.turn,
            "turn_id": self.turn_id,
            "closed": self.closed,
            "task_running": self.task_running,
        }


class CallManager:
    """全局唯一通话管理器。

    语音唤醒与 WebUI 拨号都调 `begin()`；它保证同一时刻只有一通。
    """

    def __init__(self, *, audio_queue: Any = None) -> None:
        self._lock = threading.Lock()
        self._call: CallSession | None = None
        #: 挂断后仍可能迟到的 call_id，用来识别并丢弃旧事件
        self._closed_ids: deque[str] = deque(maxlen=32)
        #: 挂断时清空它（丢弃缓存音频）
        self.audio_queue = audio_queue
        self._subscribers: list[Any] = []
        self._last_hangup: dict[str, Any] = {}

    # ---------------------------------------------------------------- 准入

    def begin(
        self,
        agent_id: str,
        *,
        source: str = "voice",
        cfg: Any = None,
    ) -> CallResult:
        """唯一拨号入口。

        拒绝的四种情况，都给出「为什么」与「下一步」：
        1. 已有通话 → 不排队、不切换、不转发；
        2. 身份不存在；
        3. 阶段不是可通话；
        4. 绑定通道缺少会话标识（无法确定目标，禁止就近发）。
        """
        with self._lock:
            if self._call is not None:
                current = self._call
                return CallResult(
                    ok=False,
                    code=409,
                    reason=f"正在与「{current.agent_name}」通话中",
                    next_step="先挂断当前通话，再拨另一位。",
                    payload={
                        "in_call": True,
                        "current": current.to_dict(),
                        "note": "不会排队，也不会自动转接。",
                    },
                )

            store = IdentityStore()
            identity = store.by_id(agent_id, cfg)
            if identity is None:
                return CallResult(
                    ok=False, code=404, reason=f"未知的 Agent：{agent_id}",
                    next_step="在 WebUI「我的 Agent」里先登记这个身份。",
                )
            if identity.get("stage") != CALLABLE:
                from .identity import stage_meta

                reason, next_step = stage_meta(identity.get("stage", ""))
                return CallResult(
                    ok=False, code=409,
                    reason=f"「{identity.get('name') or agent_id}」当前不可通话"
                           f"（{identity.get('stage')}）",
                    next_step=next_step,
                    payload={"stage": identity.get("stage"), "detail": reason},
                )
            channel = store.channel_of(agent_id, cfg) or {}
            if not channel.get("session_ref"):
                return CallResult(
                    ok=False, code=409,
                    reason="这个身份还没有绑定原生会话",
                    next_step="让 Agent 在目标项目里重新登记一次（只给项目路径不够）。",
                    payload={"stage": identity.get("stage")},
                )

            call = CallSession(
                call_id=uuid.uuid4().hex,
                agent_id=agent_id,
                agent_name=identity.get("name") or agent_id,
                channel_id=channel.get("channel_id", ""),
                session_ref=channel.get("session_ref", ""),
                project=channel.get("project", ""),
                voice_id=identity.get("voice_id", ""),
                source=source,
                started_at=time.time(),
            )
            self._call = call
            self._last_hangup = {}
            _log.info(
                "通话开始 %s（%s，来源 %s，会话 %s）",
                call.call_id[:8], call.agent_name, source, call.session_ref,
            )
            return CallResult(ok=True, code=200, payload={"call": call.to_dict()})

    @property
    def current(self) -> CallSession | None:
        with self._lock:
            return self._call

    def in_call(self) -> bool:
        with self._lock:
            return self._call is not None

    def owns(self, call_id: str) -> bool:
        with self._lock:
            return self._call is not None and self._call.call_id == call_id

    # ---------------------------------------------------------------- 轮次

    def next_turn(self, call_id: str) -> str:
        """开新一轮。只对当前通话有效。"""
        with self._lock:
            call = self._call
            if call is None or call.call_id != call_id:
                return ""
            return call.next_turn()

    def accept_reply(
        self,
        *,
        agent_id: str,
        call_id: str,
        turn_id: str,
        text: str = "",
        speech_text: str = "",
        done: bool = True,
    ) -> CallResult:
        """接收 Agent 回传。三道归属校验，任一不过就丢弃。"""
        with self._lock:
            call = self._call

            # 1. 已挂断：即便 call_id 曾经存在，也一律丢弃（迟到回复）
            if call is None:
                if call_id in self._closed_ids:
                    return CallResult(
                        ok=False, code=409,
                        reason="这通电话已经挂断",
                        next_step="回复已丢弃，不会再播报。",
                        payload={"accepted": False, "reason": "call_closed"},
                    )
                return CallResult(
                    ok=False, code=409, reason="当前没有进行中的通话",
                    next_step="等下一次唤醒再回复。",
                    payload={"accepted": False, "reason": "no_call"},
                )

            # 2. 归属：这通电话属于别的身份
            if call.agent_id != agent_id:
                return CallResult(
                    ok=False, code=409,
                    reason=f"这通电话属于「{call.agent_name}」，不是你的",
                    next_step="不要在别的身份的通话里回传。",
                    payload={"accepted": False, "reason": "wrong_agent",
                             "owner": call.agent_id},
                )

            # 3. call_id 不符：旧通话的迟到事件
            if call.call_id != call_id:
                return CallResult(
                    ok=False, code=409,
                    reason="通话已更换，这是上一通的回复",
                    next_step="回复已丢弃。",
                    payload={"accepted": False, "reason": "stale_call",
                             "expected": call.call_id},
                )

            # 4. 重复轮次：同一轮只播一次
            if turn_id in call.accepted_turns:
                return CallResult(
                    ok=False, code=409,
                    reason="这一轮已经回传过",
                    next_step="回复已丢弃，避免重复播报。",
                    payload={"accepted": False, "reason": "duplicate_turn"},
                )

            # 5. 只能回传当前轮（或首轮）
            if call.turn_id and turn_id != call.turn_id:
                return CallResult(
                    ok=False, code=409,
                    reason="不是当前轮次",
                    next_step="请回传最新一轮。",
                    payload={"accepted": False, "reason": "stale_turn",
                             "expected": call.turn_id},
                )

            call.accepted_turns.append(turn_id)
            if done:
                call.task_running = True

            speech = speech_text.strip() if speech_text else ""
            used_clean = False
            if not speech:
                speech = clean_speech_text(text)
                used_clean = True

        return CallResult(
            ok=True,
            code=200,
            payload={
                "accepted": True,
                "call_id": call_id,
                "turn_id": turn_id,
                "text_len": len(text),
                "speech": speech,
                "speech_source": "cleaned" if used_clean else "agent",
                "done": done,
            },
        )

    # ---------------------------------------------------------------- 挂断

    def hangup(self, *, reason: str = "user", call_id: str | None = None) -> CallResult:
        """结束通话。

        - 带 `call_id` 时只在匹配时挂断：**旧窗口迟到的关闭信号不会挂断新通话**。
        - 立即清空音频队列与订阅（丢弃缓存音频）。
        - **不取消宿主任务**：只标记 `task_running`，交由 Agent 自己跑完。
        """
        with self._lock:
            call = self._call
            if call is None:
                return CallResult(
                    ok=True, code=200, reason="没有进行中的通话",
                    payload={"hangup": False},
                )
            if call_id is not None and call.call_id != call_id:
                return CallResult(
                    ok=False, code=409,
                    reason="这条挂断信号属于别的通话",
                    next_step="已忽略，当前通话不受影响。",
                    payload={"hangup": False, "reason": "stale_hangup"},
                )
            call.closed = True
            self._closed_ids.append(call.call_id)
            self._call = None
            label = HANGUP_REASONS.get(reason, reason)
            self._last_hangup = {
                "call_id": call.call_id,
                "agent_id": call.agent_id,
                "agent_name": call.agent_name,
                "reason": reason,
                "label": label,
                "at": time.time(),
                "task_running": call.task_running,
                "turns": call.turn,
            }
            drained = self._drain_audio()
            _log.info("通话结束 %s（%s）", call.call_id[:8], label)

        return CallResult(
            ok=True, code=200,
            payload={
                "hangup": True,
                "reason": reason,
                "label": label,
                "drained_audio": drained,
                "task_running": call.task_running,
                "note": "后台任务继续；已回到待唤醒。" if call.task_running else "已回到待唤醒。",
            },
        )

    def _drain_audio(self) -> int:
        """丢弃缓存音频。返回丢弃的块数。"""
        queue_obj = self.audio_queue
        if queue_obj is None:
            return 0
        count = 0
        try:
            while True:
                queue_obj.get_nowait()
                count += 1
        except Exception:  # noqa: BLE001 - queue.Empty 或自定义队列
            return count

    @property
    def last_hangup(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._last_hangup)

    # ---------------------------------------------------------------- 播报控制

    def is_closed_event(self, call_id: str) -> bool:
        """这条事件是不是已经挂断的通话留下的。"""
        with self._lock:
            return call_id in self._closed_ids

    def note_wake_generation(self, call_id: str, generation: int) -> None:
        """记下建立通话时的词表版本，用于判断「通话中改过词」。"""
        with self._lock:
            if self._call is not None and self._call.call_id == call_id:
                self._call.wake_generation = int(generation)

    def rebind_after_hangup(self) -> bool:
        """是否需要把新词表延后到挂断后应用。

        返回 True 表示「现在还在通话，词表变更应当排队等挂断」。
        """
        with self._lock:
            return self._call is not None
