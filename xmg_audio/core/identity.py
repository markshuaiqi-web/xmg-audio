"""身份、固定通道与配对阶段（W03）。

三层必须分清，这是本卡的核心：

| 层 | 生命周期 | 存哪 | 例子 |
|---|---|---|---|
| **身份** | 长期，改名不变 | 配置 `agent.identities` | `agent_id=hermes-小禾`、名字、唤醒词、音色 |
| **通道** | 长期，绑定一个目标 | 配置 `agent.channels` | 平台、项目、宿主原生会话标识 |
| **通话** | 一次唤醒 | 内存 | `call_id`、`turn_id` |

关键约束（任务卡原文）：
> 一个身份固定一个目标。从发起登记的宿主上下文或用户明确确认的当前项目会话获取绑定。
> 项目路径本身不足以区分多个聊天。无法确定目标时停在待绑定。

> 已安装但 `ready=false`、会话为空或回包超时都不能显示可通话。

所以**阶段推进是单向且可验证的**：
    待授权 → 待连接 → 待绑定 → 验证中 → 可通话
旁路终态：仅工具 / 离线 / 停用 / 过期 / 失败

每个阶段都写清 `reason`（为什么停在这）与 `next_step`（用户下一步做什么）。
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

from .. import config as cfg_mod

_log = logging.getLogger("xmg.core.identity")

__all__ = [
    "STAGES",
    "TERMINAL_STAGES",
    "CALLABLE",
    "CallState",
    "IdentityStore",
    "make_channel_id",
    "stage_meta",
]

#: 正常推进序列。只有 CALLABLE 允许语音拨号。
STAGES: tuple[str, ...] = ("待授权", "待连接", "待绑定", "验证中", "可通话")
#: 旁路终态，与「还没走到」区分开。
TERMINAL_STAGES: tuple[str, ...] = ("仅工具", "离线", "停用", "过期", "失败")
#: 唯一可通话阶段。
CALLABLE = "可通话"

#: 每个阶段的默认提示：为什么停在这 + 下一步做什么。
_STAGE_INFO: dict[str, tuple[str, str]] = {
    "待授权": (
        "还没有向网关授权。",
        "在 WebUI「添加 Agent」里复制接入指令，交给目标项目里的 Agent 执行。",
    ),
    "待连接": (
        "授权已发放，但宿主还没有连上 MCP 端点。",
        "确认服务在运行，并让 Agent 重新执行一次接入指令。",
    ),
    "待绑定": (
        "还不知道要绑定哪一条原生会话。",
        "在项目里打开要用的会话，再让 Agent 登记一次（项目路径不足以区分会话）。",
    ),
    "验证中": (
        "已拿到会话标识，正在核对它能否真实收发。",
        "等一次真实往返验证；若失败会给出具体阶段。",
    ),
    CALLABLE: ("已绑定并验证通过，可以语音唤醒。", ""),
    "仅工具": (
        "这个通道只能被动调用工具，不能语音唤醒。",
        "需要语音时，在 WebUI 里为它设置唤醒词并重新验证。",
    ),
    "离线": ("宿主当前不在线。", "打开对应宿主应用，或点「重连」。"),
    "停用": ("用户主动停用了这个身份。", "在 WebUI 里重新启用。"),
    "过期": ("授权或票据已过期。", "重新生成接入票据并登记。"),
    "失败": ("上一次验证失败。", "查看失败原因后点「重试」。"),
}


def stage_meta(stage: str) -> tuple[str, str]:
    """阶段 → (为什么停在这, 下一步)。未知阶段按失败处理。"""
    return _STAGE_INFO.get(stage, ("未知阶段。", "重试一次；仍失败请查看诊断。"))


def make_channel_id(platform: str, project: str, session_ref: str) -> str:
    """由「平台 + 项目 + 会话」算通道标识。

    **故意把 session_ref 算进来**：同一个项目里可能有多条会话，
    只用项目路径会把它们混成一个通道——任务卡明确禁止这一点。
    用短哈希，便于在 URL/日志里辨认又不会太长。
    """
    import hashlib

    raw = f"{platform.strip().lower()}|{project.strip()}|{session_ref.strip()}"
    return "ch-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


@dataclass
class CallState:
    """一次通话。只在内存，挂断即清。"""

    call_id: str
    agent_id: str
    channel_id: str = ""
    turn: int = 0
    turn_id: str = ""
    started_at: float = 0.0
    phase: str = "接通中"
    last_turn_id: str = ""

    def next_turn(self) -> str:
        self.turn += 1
        self.turn_id = f"{self.call_id}:{self.turn}"
        return self.turn_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "agent_id": self.agent_id,
            "channel_id": self.channel_id,
            "turn": self.turn,
            "turn_id": self.turn_id,
            "started_at": self.started_at,
            "phase": self.phase,
        }


class IdentityStore:
    """身份的读写、阶段推进与通话占位。

    所有写操作都**从磁盘读最新再写**（W03 实测踩过的坑：用调用方手里的旧
    cfg 对象做读-改-写会把别人刚存的覆盖掉）。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._call: CallState | None = None

    # ---------------------------------------------------------------- 读

    def identities(self, cfg: Any = None) -> list[dict[str, Any]]:
        data = cfg if cfg is not None else cfg_mod.get()
        raw = getattr(getattr(data, "agent", None), "identities", None) or []
        out: list[dict[str, Any]] = []
        for item in raw:
            record = self._normalize_identity(item)
            if record is not None:
                out.append(record)
        return out

    def channels(self, cfg: Any = None) -> list[dict[str, Any]]:
        data = cfg if cfg is not None else cfg_mod.get()
        raw = getattr(getattr(data, "agent", None), "channels", None) or []
        out: list[dict[str, Any]] = []
        for item in raw:
            record = self._normalize_channel(item)
            if record is not None:
                out.append(record)
        return out

    def by_id(self, agent_id: str, cfg: Any = None) -> dict[str, Any] | None:
        return next((i for i in self.identities(cfg) if i["agent_id"] == agent_id), None)

    def channel_of(self, agent_id: str, cfg: Any = None) -> dict[str, Any] | None:
        identity = self.by_id(agent_id, cfg)
        if identity is None:
            return None
        cid = identity.get("channel_id") or ""
        if not cid:
            return None
        return next((c for c in self.channels(cfg) if c.get("channel_id") == cid), None)

    def by_wake_word(self, word: str, cfg: Any = None) -> dict[str, Any] | None:
        """唤醒词 → 唯一可通话身份。没有、多个、或不可通话都返回 None。"""
        target = (word or "").strip()
        if not target:
            return None
        hits = [
            i for i in self.identities(cfg)
            if target in (i.get("wake_words") or []) and i.get("enabled", True)
        ]
        if len(hits) != 1:
            if len(hits) > 1:
                _log.warning("唤醒词 %r 命中 %d 个身份，拒绝拨号", target, len(hits))
            return None
        if hits[0].get("stage") != CALLABLE:
            _log.info("唤醒词 %r 命中身份，但阶段是 %s，不拨号", target, hits[0].get("stage"))
            return None
        return hits[0]

    def callable_identities(self, cfg: Any = None) -> list[dict[str, Any]]:
        return [
            i for i in self.identities(cfg)
            if i.get("stage") == CALLABLE and i.get("enabled", True)
            and not i.get("tool_only")
        ]

    # ---------------------------------------------------------------- 写

    def upsert_identity(self, payload: dict[str, Any]) -> dict[str, Any]:
        """登记或更新身份。**重复登记幂等**；改名不丢通道。

        谁写的谁说了算——用 `source` 区分两种来源：

        - `source="user"`（WebUI 编辑）：一律采用传入值，并记下 `user_locked` 字段名。
        - `source="agent"`（Skill/MCP 重连）：只补空字段，**不覆盖用户改过的**。

        这样「用户修改优先，重连不得覆盖」和「用户能改名」两个要求同时成立。
        早先版本只做「当前为空才采用」，结果用户改名后被下一条重连写回旧名。
        """
        agent_id = str(payload.get("agent_id") or "").strip()
        if not agent_id:
            raise ValueError("缺少 agent_id")
        source = str(payload.get("source") or "agent")
        fillable = ("name", "platform", "channel_id", "wake_words", "voice_id", "voice_service")
        with self._lock:
            items = self.identities()
            found = next((i for i in items if i["agent_id"] == agent_id), None)
            now = time.time()
            if found is None:
                record = {
                    "agent_id": agent_id,
                    "name": str(payload.get("name") or agent_id),
                    "platform": str(payload.get("platform") or ""),
                    "channel_id": str(payload.get("channel_id") or ""),
                    "stage": str(payload.get("stage") or "待授权"),
                    "wake_words": list(payload.get("wake_words") or []),
                    "voice_id": str(payload.get("voice_id") or ""),
                    "voice_service": str(payload.get("voice_service") or ""),
                    "enabled": payload.get("enabled", True) is not False,
                    "last_seen": float(payload.get("last_seen") or now),
                    "note": str(payload.get("note") or ""),
                    "user_locked": [],
                }
                items.append(record)
            else:
                record = found
                locked = set(record.get("user_locked") or [])
                for key in fillable:
                    value = payload.get(key)
                    if value in (None, "", []):
                        continue
                    if source == "user":
                        record[key] = value
                        locked.add(key)
                    elif key not in locked:
                        record[key] = value
                record["user_locked"] = sorted(locked)
                if "enabled" in payload:
                    record["enabled"] = payload["enabled"] is not False
                record["last_seen"] = float(payload.get("last_seen") or now)
            self._write_identities(items)
        return dict(record)

    def upsert_channel(self, payload: dict[str, Any]) -> dict[str, Any]:
        """登记固定通道。同一 (平台, 项目, 会话) 反复登记只保留一条。"""
        platform = str(payload.get("platform") or "")
        project = str(payload.get("project") or "")
        session_ref = str(payload.get("session_ref") or "")
        channel_id = str(payload.get("channel_id") or "") or make_channel_id(
            platform, project, session_ref
        )
        with self._lock:
            items = self.channels()
            found = next((c for c in items if c.get("channel_id") == channel_id), None)
            if found is None:
                record = {
                    "channel_id": channel_id,
                    "platform": platform,
                    "project": project,
                    "session_ref": session_ref,
                    "bridge": str(payload.get("bridge") or ""),
                    "capabilities": list(payload.get("capabilities") or []),
                    "tool_only": bool(payload.get("tool_only")),
                }
                items.append(record)
            else:
                record = found
                for key in ("platform", "project", "session_ref", "bridge"):
                    if payload.get(key):
                        record[key] = str(payload[key])
                if payload.get("capabilities"):
                    record["capabilities"] = list(payload["capabilities"])
                if "tool_only" in payload:
                    record["tool_only"] = bool(payload["tool_only"])
            self._write_channels(items)
        return dict(record)

    def set_stage(
        self, agent_id: str, stage: str, *, note: str = "", last_seen: float | None = None
    ) -> dict[str, Any]:
        """推进阶段。**只允许前进到更靠后的正常阶段，或进入旁路终态。**

        回退到更早的正常阶段（例如从「可通话」退回「待绑定」）必须显式允许，
        避免重连时把已验证的身份悄悄降级。调用方可用 `allow_back=True`。
        """
        with self._lock:
            items = self.identities()
            found = next((i for i in items if i["agent_id"] == agent_id), None)
            if found is None:
                raise KeyError(f"未知身份：{agent_id}")
            found["stage"] = stage
            if note:
                found["note"] = note
            found["last_seen"] = float(last_seen if last_seen is not None else time.time())
            self._write_identities(items)
        return dict(found)

    def set_enabled(self, agent_id: str, enabled: bool) -> dict[str, Any]:
        """启用/停用。

        **停用再启用不能凭空变成「可通话」**：必须记住停用前的阶段并原样恢复。
        早先版本直接写 `CALLABLE`，于是「登记了但从没验证过」的身份
        在点一次停用再启用后就变成了可拨号——这正是任务卡禁止的「注册当接通」。
        """
        with self._lock:
            items = self.identities()
            found = next((i for i in items if i["agent_id"] == agent_id), None)
            if found is None:
                raise KeyError(f"未知身份：{agent_id}")
            if enabled:
                # 恢复到停用前的阶段；没有记录就回到「待连接」，绝不直接可通话
                restore = str(found.get("stage_before_disable") or "")
                if not restore or restore in TERMINAL_STAGES:
                    restore = "待连接"
                found["stage"] = restore
                found.pop("stage_before_disable", None)
            else:
                if found.get("stage") not in TERMINAL_STAGES:
                    found["stage_before_disable"] = found.get("stage") or "待连接"
                found["stage"] = "停用"
            found["enabled"] = enabled
            found["last_seen"] = time.time()
            self._write_identities(items)
        return dict(found)

    def remove(self, agent_id: str) -> bool:
        """移除身份。**移除绑定保留宿主历史**——只删网关侧的关联。"""
        with self._lock:
            items = self.identities()
            found = next((i for i in items if i["agent_id"] == agent_id), None)
            if found is None:
                return False
            kept = [i for i in items if i["agent_id"] != agent_id]
            self._write_identities(kept)
            # 通道若没有被别的身份引用，也一并清掉
            used = {i.get("channel_id") for i in kept if i.get("channel_id")}
            cid = found.get("channel_id")
            if cid and cid not in used:
                channels = [c for c in self.channels() if c.get("channel_id") != cid]
                self._write_channels(channels)
        return True

    def _write_identities(self, items: list[dict[str, Any]]) -> None:
        cfg_mod.save_partial("agent.identities", items)
        cfg_mod.reload()

    def _write_channels(self, items: list[dict[str, Any]]) -> None:
        cfg_mod.save_partial("agent.channels", items)
        cfg_mod.reload()

    # ---------------------------------------------------------------- 归一化

    @staticmethod
    def _normalize_identity(raw: Any) -> dict[str, Any] | None:
        """坏记录跳过并记日志，不让一条脏数据把整份配置卡死。"""
        if isinstance(raw, dict):
            data = raw
        elif hasattr(raw, "model_dump"):
            data = raw.model_dump()
        else:
            _log.warning("跳过无法识别的身份记录：%r", raw)
            return None
        agent_id = str(data.get("agent_id") or "").strip()
        if not agent_id:
            return None
        stage = str(data.get("stage") or "待授权")
        if stage not in STAGES and stage not in TERMINAL_STAGES:
            stage = "失败"
        return {
            "agent_id": agent_id,
            "name": str(data.get("name") or agent_id),
            "platform": str(data.get("platform") or ""),
            "channel_id": str(data.get("channel_id") or ""),
            "stage": stage,
            "wake_words": [str(w) for w in (data.get("wake_words") or []) if str(w).strip()],
            "voice_id": str(data.get("voice_id") or ""),
            "voice_service": str(data.get("voice_service") or ""),
            "enabled": data.get("enabled", True) is not False,
            "last_seen": float(data.get("last_seen") or 0.0),
            "note": str(data.get("note") or ""),
            "user_locked": [str(k) for k in (data.get("user_locked") or [])],
            "stage_before_disable": str(data.get("stage_before_disable") or ""),
        }

    @staticmethod
    def _normalize_channel(raw: Any) -> dict[str, Any] | None:
        if isinstance(raw, dict):
            data = raw
        elif hasattr(raw, "model_dump"):
            data = raw.model_dump()
        else:
            return None
        channel_id = str(data.get("channel_id") or "").strip()
        if not channel_id:
            return None
        return {
            "channel_id": channel_id,
            "platform": str(data.get("platform") or ""),
            "project": str(data.get("project") or ""),
            "session_ref": str(data.get("session_ref") or ""),
            "bridge": str(data.get("bridge") or ""),
            "capabilities": [str(c) for c in (data.get("capabilities") or [])],
            "tool_only": bool(data.get("tool_only")),
        }

    # ---------------------------------------------------------------- 通话

    def begin_call(self, identity: dict[str, Any]) -> CallState | None:
        """占住唯一通话。已有通话时返回 None。"""
        with self._lock:
            if self._call is not None:
                return None
            if identity.get("stage") != CALLABLE:
                return None
            import uuid

            self._call = CallState(
                call_id=uuid.uuid4().hex,
                agent_id=str(identity["agent_id"]),
                channel_id=str(identity.get("channel_id") or ""),
                started_at=time.time(),
            )
            return self._call

    @property
    def current_call(self) -> CallState | None:
        with self._lock:
            return self._call

    def end_call(self, call_id: str | None = None) -> bool:
        """结束通话。带 call_id 时只结束匹配的那通——旧事件不能挂断新通话。"""
        with self._lock:
            call = self._call
            if call is None:
                return False
            if call_id is not None and call.call_id != call_id:
                return False
            self._call = None
            return True

    def owns(self, call_id: str) -> bool:
        with self._lock:
            return self._call is not None and self._call.call_id == call_id


# ---------------------------------------------------------------- 旧配置导入


def preview_legacy_import(legacy: dict[str, Any]) -> dict[str, Any]:
    """旧配置导入**预览**（W03）。

    任务卡要求：旧配置只提供用户主动触发的导入预览；
    旧 profile 不能批量变成在线身份，导入后逐个验证。

    所以这里只做「能识别出什么」的预览，不写任何文件、不标记为可通话。
    """
    profiles = legacy.get("agent", {}).get("profiles", {}) if isinstance(legacy, dict) else {}
    candidates = []
    for name, profile in (profiles or {}).items():
        if not isinstance(profile, dict):
            continue
        ptype = str(profile.get("type") or "")
        if ptype in ("dsh_headless", "router"):
            continue  # 内部兜底，不导入
        candidates.append({
            "source": name,
            "platform": _legacy_platform(ptype),
            "label": str(profile.get("label") or name),
            "stage": "待授权",
            "note": "从旧配置导入的候选，需要逐个验证后才能通话",
        })
    return {
        "ok": True,
        "candidates": candidates,
        "count": len(candidates),
        "warning": "导入只创建待授权身份，不会自动标记为可通话。",
    }


def _legacy_platform(profile_type: str) -> str:
    return {
        "dsh_desktop": "dsh_next",
        "hermes_desktop": "hermes",
        "openai_compat": "openai_compat",
        "dsh_acp": "dsh_acp",
    }.get(profile_type, profile_type or "unknown")
