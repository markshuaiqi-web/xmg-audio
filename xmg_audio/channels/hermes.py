"""Hermes Desktop 固定通道（F01）。

从旧版 `../xmg_audio/agents/hermes_desktop.py` + `../plugins/hermes-desktop/plugin.js`
移植**已经跑通过**的桥协议。文件格式一个字不改——用户机器上装着的插件就是那个版本，
改协议等于让插件失联。

协议（与插件一一对应）：

    网关写 wake.json    {id, at}                 → 插件回 wake-ack.json {id, ready, session}
    网关写 request.json {id, call, text, turn}   → 插件写 response.json {id, accepted, text, done, error}
    网关写 cancel.json  {id}

与旧版的三点**关键差别**（任务卡点名要改的）：

1. **不做焦点/上一次会话的兜底**。旧插件在失焦时沿用「上一次读到的会话」，
   迁过来必须改成：每次提交前核对 `linked_session()` 与持久绑定，不符就拒绝。
2. 显式区分失败类型：超时 / 宿主离线 / 无权限 / 会话不符，各有中文原因与下一步。
3. `verify_roundtrip()`：投递**需要独立生成**的随机标记（要求倒序回复），
   只回显不算通过。
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from ..interfaces import ReplyUpdate

_log = logging.getLogger("xmg.channels.hermes")

__all__ = ["BRIDGE_FILES", "FAIL_KINDS", "HermesChannel", "read_record", "write_record"]

#: 桥目录里的文件。与插件逐字对应，不要改名。
BRIDGE_FILES = ("wake.json", "wake-ack.json", "request.json", "response.json",
                "cancel.json", "window.json")

#: 失败类型。UI 与日志据此给不同文案。
FAIL_KINDS = {
    "timeout": "宿主没有在预期时间内回复",
    "offline": "宿主插件没有在轮询（Hermes 可能已关闭或插件未加载）",
    "no_permission": "桥目录不可写，或插件没有读取权限",
    "session_mismatch": "当前打开的不是绑定的那条会话",
    "no_session": "插件还没绑上任何会话",
    "rejected": "宿主明确拒绝了这次请求",
}

#: 心跳判定：插件 220ms 轮询，1s 心跳足够宽。
HEARTBEAT_TTL_SEC = 6.0


def read_record(directory: Path, filename: str) -> dict[str, Any]:
    """读一个 JSON 记录。文件不存在或坏掉都返回 {}，不抛。"""
    try:
        data = json.loads((Path(directory) / filename).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_record(directory: Path, filename: str, record: dict[str, Any]) -> None:
    """原子写：先写临时文件再 replace。插件随时可能在读，不能让它读到半截。"""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=directory, delete=False, suffix=".tmp"
    ) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(record, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, directory / filename)
    finally:
        temporary.unlink(missing_ok=True)


class HermesChannel:
    """一个 Hermes 身份对应的固定通道。

    生命周期：`open(call_id)` → `submit(text)` → `poll()` → `release()`。
    所有方法立即返回（契约要求），等待交给非阻塞 `poll()`。
    """

    def __init__(
        self,
        *,
        agent_id: str,
        bridge_dir: str | Path,
        bound_session: str = "",
        turn_timeout: float = 120.0,
        ack_timeout: float = 15.0,
        max_text: int = 4000,
    ) -> None:
        self.agent_id = agent_id
        self.bridge_dir = Path(str(bridge_dir)).expanduser()
        self.bridge_dir.mkdir(parents=True, exist_ok=True)
        #: 持久绑定的原生会话标识。**每次提交前都要核对**。
        self.bound_session = str(bound_session or "")
        self.turn_timeout = float(turn_timeout)
        self.ack_timeout = float(ack_timeout)
        self.max_text = int(max_text)

        self._lock = threading.Lock()
        self._call: str | None = None
        self._pending: dict[str, Any] | None = None
        self._deadline = 0.0
        self._started = 0.0
        self._last_update: ReplyUpdate | None = None
        self._turn = 0

    # ---------------------------------------------------------------- 状态

    def heartbeat_age(self) -> float | None:
        """插件最后一次写 window.json 距今多少秒。None 表示没写过。"""
        record = read_record(self.bridge_dir, "window.json")
        at = record.get("at")
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            return None
        return max(0.0, time.time() - float(at) / 1000.0)

    def host_online(self) -> bool:
        """插件是否在轮询。判定依据是 window.json 的时间戳。"""
        age = self.heartbeat_age()
        return age is not None and age <= HEARTBEAT_TTL_SEC

    def live_session(self) -> str:
        """插件当前打开的原生会话。空表示没有会话（不是「沿用上次」）。"""
        record = read_record(self.bridge_dir, "window.json")
        return str(record.get("session_id") or "").strip()

    def failure_kind(self) -> str:
        """当前通道的失败类型；健康时返回空串。"""
        if not self.host_online():
            return "offline"
        live = self.live_session()
        if not live:
            return "no_session"
        if self.bound_session and live != self.bound_session:
            return "session_mismatch"
        return ""

    def failure_reason(self, kind: str = "") -> tuple[str, str]:
        """(原因, 下一步)。"""
        kind = kind or self.failure_kind()
        if not kind:
            return "", ""
        reason = FAIL_KINDS.get(kind, "通道异常")
        steps = {
            "offline": "打开 Hermes 并进入这条对话，让插件开始轮询。",
            "no_session": "在 Hermes 里打开目标对话，再回来重连。",
            "session_mismatch": "Hermes 现在开的是别的对话。切回绑定的那条再来。",
            "no_permission": "检查桥目录权限：它应当在当前用户可读写的位置。",
            "timeout": "宿主太忙或没有回复。稍后重试，或先看 Hermes 窗口。",
            "rejected": "宿主拒绝了这次请求，详情见 Hermes 窗口。",
        }
        return reason, steps.get(kind, "重试一次；仍失败请查看诊断。")

    def writable(self) -> bool:
        """桥目录可写吗（能写才不会白等）。"""
        try:
            probe = self.bridge_dir / ".xmg-probe"
            probe.write_text("1", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return True
        except OSError:
            return False

    # ---------------------------------------------------------------- 周期

    def open(self, call_id: str) -> bool:
        """开始一通：写 wake.json，等插件 ack。立即返回。"""
        with self._lock:
            self._call = call_id
            self._pending = None
            self._last_update = None
            self._turn = 0
        if not self.writable():
            _log.warning("桥目录不可写：%s", self.bridge_dir)
            with self._lock:
                self._call = None
            return False
        try:
            write_record(self.bridge_dir, "wake.json", {"id": call_id, "at": _now_ms()})
        except OSError as exc:
            _log.warning("写 wake.json 失败：%s", exc)
            with self._lock:
                self._call = None
            return False
        return True

    def acked(self) -> bool:
        """插件是否确认了这次唤醒，且确认的正是绑定的会话。"""
        with self._lock:
            call = self._call
        if call is None:
            return False
        ack = read_record(self.bridge_dir, "wake-ack.json")
        if ack.get("id") != call or ack.get("ready") is not True:
            return False
        session = str(ack.get("session") or "").strip()
        if not session:
            return False
        return not self.bound_session or session == self.bound_session

    def submit(self, text: str) -> bool:
        """提交一句。目标会话对不上就**一个字都不发**。"""
        if not self.acked():
            return False
        problem = self.failure_kind()
        if problem:
            _log.info("拒绝提交（%s）：%s", problem, FAIL_KINDS.get(problem, ""))
            return False
        with self._lock:
            call = self._call
            self._turn += 1
            turn = self._turn
        request_id = str(uuid.uuid4())
        record = {
            "id": request_id,
            "call": call,
            "turn": turn,
            # 把目标会话一起写明，插件会再核对一次（新插件支持，旧插件忽略）
            "session_id": self.bound_session or "",
            "text": (text or "")[: self.max_text],
        }
        try:
            write_record(self.bridge_dir, "request.json", record)
        except OSError as exc:
            _log.warning("写 request.json 失败：%s", exc)
            return False
        now = time.monotonic()
        with self._lock:
            self._pending = record
            self._deadline = now + self.turn_timeout
            self._started = now
            self._last_update = None
        return True

    def poll(self) -> ReplyUpdate | None:
        """非阻塞取进展。过期/错轮的回复一律丢弃。"""
        with self._lock:
            pending = dict(self._pending) if self._pending else None
            deadline = self._deadline
            started = self._started
        if pending is None:
            return None
        now = time.monotonic()
        if now >= deadline:
            reason, step = self.failure_reason("timeout")
            return self._emit(ReplyUpdate(done=True, error=f"{reason}（{step}）"), clear=True)

        response = read_record(self.bridge_dir, "response.json")
        if response.get("id") != pending["id"]:
            # 插件还没认领。超时后按失败收尾。
            if now - started >= self.ack_timeout:
                kind = self.failure_kind() or "timeout"
                reason, step = self.failure_reason(kind)
                return self._emit(ReplyUpdate(done=True, error=f"{reason}（{step}）"), clear=True)
            return None

        update = ReplyUpdate(
            text=str(response.get("text") or ""),
            done=response.get("done") is True,
            error=str(response.get("error") or ""),
            reconnect=response.get("reconnect") is True,
        )
        return self._emit(update, clear=update.done or bool(update.error))

    @property
    def pending(self) -> bool:
        with self._lock:
            return self._pending is not None

    def cancel(self) -> None:
        """用户明确要停：写 cancel.json，让插件去停宿主里那一轮。"""
        with self._lock:
            pending, self._pending = self._pending, None
        if pending is None:
            return
        try:
            write_record(self.bridge_dir, "cancel.json", {"id": pending["id"]})
        except OSError as exc:
            _log.warning("写 cancel.json 失败：%s", exc)

    def release(self) -> None:
        """挂断：只释放本地绑定，**不向宿主发取消**（任务卡明确要求分开）。"""
        with self._lock:
            self._pending = None
            self._last_update = None
            self._call = None

    def _emit(self, update: ReplyUpdate, *, clear: bool) -> ReplyUpdate | None:
        with self._lock:
            if update == self._last_update:
                if clear:
                    self._pending = None
                return None
            self._last_update = update
            if clear:
                self._pending = None
        return update

    # ---------------------------------------------------------------- 往返验证

    def verify_roundtrip(self, *, timeout: float = 90.0) -> dict[str, Any]:
        """真实往返验证（F01 第 3 条）。

        做法：发一个随机标记，要求 Agent **把标记倒序回复**。
        只回显原标记**不算通过**——倒序必须由它自己生成，才能证明这是
        针对本次请求的真实回复，而不是缓存、心跳或原样回显。

        返回 `{ok, kind, detail, marker, reply, call_id, turn}`。
        """
        if not self.host_online():
            reason, step = self.failure_reason("offline")
            return {"ok": False, "kind": "offline", "detail": f"{reason}（{step}）"}
        if not self.writable():
            reason, step = self.failure_reason("no_permission")
            return {"ok": False, "kind": "no_permission", "detail": f"{reason}（{step}）"}

        call_id = f"verify-{uuid.uuid4().hex[:12]}"
        if not self.open(call_id):
            return {"ok": False, "kind": "no_permission", "detail": "无法写入桥目录"}

        # 等 ack（有界）
        deadline = time.monotonic() + min(8.0, timeout)
        while time.monotonic() < deadline:
            if self.acked():
                break
            time.sleep(0.1)
        else:
            self.release()
            kind = self.failure_kind() or "no_session"
            reason, step = self.failure_reason(kind)
            return {"ok": False, "kind": kind, "detail": f"{reason}（{step}）"}

        marker = uuid.uuid4().hex[:8]
        expected = marker[::-1]
        prompt = (
            f"这是一次接入验证。请只回复下面这串字符的**倒序**，不要加任何解释：\n"
            f"{marker}"
        )
        if not self.submit(prompt):
            self.release()
            kind = self.failure_kind() or "rejected"
            reason, step = self.failure_reason(kind)
            return {"ok": False, "kind": kind, "detail": f"{reason}（{step}）"}

        text = ""
        final = ""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            update = self.poll()
            if update is not None:
                if update.error:
                    self.release()
                    return {"ok": False, "kind": "rejected", "detail": update.error,
                            "marker": marker}
                if update.text:
                    text = update.text
                if update.done:
                    final = update.text or text
                    break
            time.sleep(0.2)
        turn = self._turn
        self.release()

        reply = (final or text).strip()
        if not reply:
            reason, step = self.failure_reason("timeout")
            return {"ok": False, "kind": "timeout", "detail": f"{reason}（{step}）",
                    "marker": marker, "call_id": call_id, "turn": turn}

        # 判定：回复里必须出现**倒序**标记；只出现原标记不算
        ok = expected in reply.replace(" ", "")
        if not ok:
            return {
                "ok": False, "kind": "rejected",
                "detail": (
                    "收到了回复，但不是针对本次验证生成的（没看到倒序标记）。"
                    "可能是回显或其它来源，不算通过。"
                ),
                "marker": marker, "expected": expected, "reply": reply[:200],
                "call_id": call_id, "turn": turn,
            }
        return {
            "ok": True, "kind": "",
            "detail": "目标会话已确认，且回复由 Agent 独立生成",
            "marker": marker, "reply": reply[:200],
            "call_id": call_id, "turn": turn,
            "session": self.live_session(),
        }


def _now_ms() -> int:
    return round(time.time() * 1000)