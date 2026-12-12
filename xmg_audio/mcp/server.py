"""本机 MCP Server：Streamable HTTP + stdio 转接（W02）。

任务卡要求：
> 提供本机 MCP Server，优先 Streamable HTTP。按实际客户端需要提供 stdio 转接。
> WebUI 可复制真实连接配置。工具保持精简。

工具面（精简，只覆盖协议要求）：
    xmg_register      能力查询 + 申请接入（返回限定 token）
    xmg_profile       读取/更新自己的资料（名字、唤醒词、音色）
    xmg_status        读自己的通道状态
    xmg_reply         回传本轮回复（可选 speech_text）
    xmg_speak         请求网关播报一句
    xmg_detach        断开自己的通道

安全边界（任务卡原文）：
> 用一次性、短有效期的接入凭证换取可撤销的限定授权。拒绝过期、重放、跨身份读写。
> 禁止让 Agent 获取服务管理权限或原始语音 Key。

所以这里的 token **不是**管理令牌：它只能操作 `agent_id` 对应的那一个身份，
读不到配置、读不到密钥、拿不到 `dial`/`stop`/`service` 这类管理动作。
"""
from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any

_log = logging.getLogger("xmg.mcp")

__all__ = [
    "MCP_PROTOCOL_VERSION",
    "McpError",
    "McpServer",
    "TicketStore",
    "TOOLS",
]

#: MCP 协议版本（Streamable HTTP 需要）。
MCP_PROTOCOL_VERSION = "2025-06-18"

#: 一次性接入票据有效期上限（秒）。
MAX_TICKET_TTL = 3600


class McpError(Exception):
    """MCP 层面的错误，带 JSON-RPC 错误码。"""

    def __init__(self, message: str, code: int = -32000) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class Grant:
    """限定授权：一个 agent_id 只能操作自己的通道。"""

    token: str
    agent_id: str
    channel_id: str
    expires_at: float
    scopes: frozenset[str] = field(default_factory=lambda: frozenset({
        "profile:read", "profile:write", "status:read", "reply:write", "speak:write",
    }))
    revoked: bool = False

    def valid(self, now: float | None = None) -> bool:
        moment = time.time() if now is None else now
        return not self.revoked and moment < self.expires_at


class TicketStore:
    """一次性、短有效期的接入票据 + 可撤销的限定授权。

    票据只能换一次授权；重放、过期都被拒绝。
    """

    def __init__(self, ttl: int = 600) -> None:
        self.ttl = min(int(ttl), MAX_TICKET_TTL)
        self._lock = threading.Lock()
        self._tickets: dict[str, dict[str, Any]] = {}
        self._grants: dict[str, Grant] = {}

    # ---------------------------------------------------------------- 票据

    def create_ticket(self, agent_id: str, channel_id: str = "") -> dict[str, Any]:
        """开一张接入票据。`agent_id` 为空表示「待 Agent 自己报」的开放票。"""
        code = secrets.token_urlsafe(24)
        record = {
            "code": code,
            "agent_id": agent_id,
            "channel_id": channel_id,
            "issued_at": time.time(),
            "expires_at": time.time() + self.ttl,
            "used": False,
        }
        with self._lock:
            self._tickets[code] = record
        return dict(record)

    def redeem(self, code: str, agent_id: str = "", channel_id: str = "") -> Grant:
        """用票据换限定授权。一次性：换过就作废。"""
        with self._lock:
            record = self._tickets.get(code)
            if record is None:
                raise McpError("接入票据不存在", code=-32001)
            if record["used"]:
                raise McpError("接入票据已被使用（禁止重放）", code=-32002)
            if time.time() >= record["expires_at"]:
                record["used"] = True
                raise McpError("接入票据已过期", code=-32003)
            record["used"] = True
            # 票据绑定的身份优先；票据未绑定才接受 Agent 自报
            bound = record["agent_id"] or agent_id
            if not bound:
                raise McpError("票据未绑定身份，需要在登记时提供 agent_id", code=-32004)
            if record["agent_id"] and agent_id and record["agent_id"] != agent_id:
                raise McpError("票据与身份不符（跨身份请求）", code=-32005)
            grant = Grant(
                token=secrets.token_urlsafe(32),
                agent_id=bound,
                channel_id=record["channel_id"] or channel_id,
                expires_at=time.time() + MAX_TICKET_TTL,
            )
            self._grants[grant.token] = grant
            return grant

    # ---------------------------------------------------------------- 授权

    def authorize(self, token: str, *, scope: str, agent_id: str = "") -> Grant:
        """校验授权并检查作用域。**跨身份一律拒绝。**"""
        with self._lock:
            grant = self._grants.get(token)
        if grant is None:
            raise McpError("授权令牌无效", code=-32010)
        if not grant.valid():
            raise McpError("授权已过期或被撤销", code=-32011)
        if scope not in grant.scopes:
            raise McpError(f"授权缺少作用域：{scope}", code=-32012)
        if agent_id and agent_id != grant.agent_id:
            raise McpError("不能操作其他身份的通道", code=-32013)
        return grant

    def revoke(self, token: str) -> bool:
        with self._lock:
            grant = self._grants.get(token)
            if grant is None:
                return False
            grant.revoked = True
            return True

    def revoke_agent(self, agent_id: str) -> int:
        """撤销某个身份的全部授权。用于「撤销授权立即停止投递」。"""
        count = 0
        with self._lock:
            for grant in self._grants.values():
                if grant.agent_id == agent_id and not grant.revoked:
                    grant.revoked = True
                    count += 1
        return count

    def purge(self) -> int:
        """清理过期票据与失效授权。"""
        now = time.time()
        with self._lock:
            dead_tickets = [k for k, v in self._tickets.items() if now >= v["expires_at"]]
            for key in dead_tickets:
                del self._tickets[key]
            dead_grants = [k for k, v in self._grants.items() if not v.valid(now)]
            for key in dead_grants:
                del self._grants[key]
        return len(dead_tickets) + len(dead_grants)


#: 工具定义。**精简**：只覆盖能力查询、登记/续连、改资料、读状态、回传回复、播报。
TOOLS: list[dict[str, Any]] = [
    {
        "name": "xmg_capabilities",
        "description": "查询本机语音网关的能力与当前协议版本。不需要授权。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "xmg_register",
        "description": (
            "用一次性接入票据登记或续连自己的身份与固定通道。"
            "返回可撤销的限定授权 token；此 token 只能操作本身份。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket": {"type": "string", "description": "WebUI 生成的接入票据"},
                "agent_id": {"type": "string", "description": "稳定身份标识"},
                "name": {"type": "string", "description": "显示名"},
                "platform": {"type": "string", "description": "hermes / dsh_next / workbuddy"},
                "project": {"type": "string", "description": "项目或工作区标识"},
                "session_ref": {"type": "string", "description": "宿主原生会话标识"},
                "wake_words": {"type": "array", "items": {"type": "string"}},
                "voice_id": {"type": "string"},
            },
            "required": ["ticket"],
            "additionalProperties": False,
        },
    },
    {
        "name": "xmg_profile",
        "description": "读取或更新自己的资料（名字、唤醒词、音色）。不带参数即读取。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "token": {"type": "string"},
                "name": {"type": "string"},
                "wake_words": {"type": "array", "items": {"type": "string"}},
                "voice_id": {"type": "string"},
            },
            "required": ["token"],
            "additionalProperties": False,
        },
    },
    {
        "name": "xmg_status",
        "description": "读取自己通道的状态、配对阶段与最近错误。",
        "inputSchema": {
            "type": "object",
            "properties": {"token": {"type": "string"}},
            "required": ["token"],
            "additionalProperties": False,
        },
    },
    {
        "name": "xmg_reply",
        "description": (
            "回传本轮的回复。完整文字留在原生会话；speech_text 是给语音播报的短句。"
            "必须带 call_id 与 turn_id，防止旧轮次混入。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "token": {"type": "string"},
                "call_id": {"type": "string"},
                "turn_id": {"type": "string"},
                "text": {"type": "string", "description": "完整回复文字"},
                "speech_text": {"type": "string", "description": "给播报的精简口语"},
                "done": {"type": "boolean", "description": "本轮是否结束"},
            },
            "required": ["token", "call_id", "turn_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "xmg_speak",
        "description": "请求网关播报一句短话（会用本身份绑定的音色）。",
        "inputSchema": {
            "type": "object",
            "properties": {"token": {"type": "string"}, "text": {"type": "string"}},
            "required": ["token", "text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "xmg_detach",
        "description": "断开自己的通道并撤销授权。不影响宿主里的会话与项目。",
        "inputSchema": {
            "type": "object",
            "properties": {"token": {"type": "string"}},
            "required": ["token"],
            "additionalProperties": False,
        },
    },
]


class McpServer:
    """JSON-RPC 2.0 over MCP。传输层由 server/mcp_http.py 或 stdio 负责。"""

    def __init__(self, *, service: Any = None, ttl: int = 600) -> None:
        self.service = service
        self.tickets = TicketStore(ttl=ttl)
        self.tools = TOOLS

    # ---------------------------------------------------------------- JSON-RPC

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """处理一条 JSON-RPC 消息。通知（无 id）返回 None。"""
        if not isinstance(message, dict):
            return _error(None, -32600, "Invalid Request")
        method = message.get("method")
        msg_id = message.get("id")
        params = message.get("params") or {}

        if method is None:
            return _error(msg_id, -32600, "缺少 method")

        if str(method).startswith("notifications/"):
            # 客户端通知不需要回复
            return None

        handlers = {
            "initialize": self._initialize,
            "tools/list": self._tools_list,
            "tools/call": self._tools_call,
            "ping": lambda _p: {},
        }
        handler = handlers.get(str(method))
        if handler is None:
            return _error(msg_id, -32601, f"未知方法：{method}")
        try:
            result = handler(params)
        except McpError as exc:
            return _error(msg_id, exc.code, str(exc))
        except Exception as exc:  # noqa: BLE001 - 内部错误不能把连接打崩
            _log.exception("MCP 工具执行失败")
            return _error(msg_id, -32603, f"内部错误：{exc}")
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    # ---------------------------------------------------------------- 方法

    def _initialize(self, _params: dict[str, Any]) -> dict[str, Any]:
        return {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "xmg-audio", "version": _version()},
        }

    def _tools_list(self, _params: dict[str, Any]) -> dict[str, Any]:
        return {"tools": self.tools}

    def _tools_call(self, params: dict[str, Any]) -> dict[str, Any]:
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            raise McpError("arguments 必须是对象", code=-32602)
        impl = {
            "xmg_capabilities": self._capabilities,
            "xmg_register": self._register,
            "xmg_profile": self._profile,
            "xmg_status": self._status,
            "xmg_reply": self._reply,
            "xmg_speak": self._speak,
            "xmg_detach": self._detach,
        }.get(name)
        if impl is None:
            raise McpError(f"未知工具：{name}", code=-32601)
        payload = impl(args)
        return {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "structuredContent": payload,
            "isError": bool(payload.get("error")),
        }

    # ---------------------------------------------------------------- 工具实现

    def _capabilities(self, _args: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "server": "xmg-audio",
            "version": _version(),
            "protocol": MCP_PROTOCOL_VERSION,
            "tools": [t["name"] for t in self.tools],
            # 明确告诉 Agent：这里只有通道能力，没有管理权限
            "scopes": [
                "profile:read", "profile:write", "status:read", "reply:write", "speak:write",
            ],
            "no_admin": True,
        }

    def _register(self, args: dict[str, Any]) -> dict[str, Any]:
        ticket = str(args.get("ticket") or "")
        if not ticket:
            raise McpError("缺少 ticket", code=-32004)
        grant = self.tickets.redeem(
            ticket,
            agent_id=str(args.get("agent_id") or ""),
            channel_id=str(args.get("channel_id") or ""),
        )
        if self.service is not None:
            try:
                self.service.register_from_skill(
                    agent_id=grant.agent_id,
                    name=str(args.get("name") or ""),
                    platform=str(args.get("platform") or ""),
                    project=str(args.get("project") or ""),
                    session_ref=str(args.get("session_ref") or ""),
                    wake_words=list(args.get("wake_words") or []),
                    voice_id=str(args.get("voice_id") or ""),
                )
            except Exception as exc:  # noqa: BLE001
                _log.warning("登记写入失败：%s", exc)
                return {"error": f"登记失败：{exc}", "agent_id": grant.agent_id}
        return {
            "ok": True,
            "agent_id": grant.agent_id,
            "channel_id": grant.channel_id,
            "token": grant.token,
            "expires_at": int(grant.expires_at),
            "scopes": sorted(grant.scopes),
        }

    def _profile(self, args: dict[str, Any]) -> dict[str, Any]:
        grant = self.tickets.authorize(str(args.get("token") or ""), scope="profile:read",
                                       agent_id=str(args.get("agent_id") or ""))
        if self.service is None:
            return {"error": "服务未就绪", "agent_id": grant.agent_id}
        current = self.service.agent_profile(grant.agent_id)
        patch = {
            k: args[k] for k in ("name", "wake_words", "voice_id")
            if k in args and args[k] not in (None, "")
        }
        if patch:
            self.tickets.authorize(str(args.get("token") or ""), scope="profile:write",
                                   agent_id=grant.agent_id)
            return {"ok": True, "agent_id": grant.agent_id,
                    "profile": self.service.update_agent_profile(grant.agent_id, patch)}
        return {"ok": True, "agent_id": grant.agent_id, "profile": current}

    def _status(self, args: dict[str, Any]) -> dict[str, Any]:
        grant = self.tickets.authorize(str(args.get("token") or ""), scope="status:read",
                                       agent_id=str(args.get("agent_id") or ""))
        if self.service is None:
            return {"error": "服务未就绪", "agent_id": grant.agent_id}
        return {"ok": True, "agent_id": grant.agent_id,
                "status": self.service.agent_status(grant.agent_id)}

    def _reply(self, args: dict[str, Any]) -> dict[str, Any]:
        grant = self.tickets.authorize(str(args.get("token") or ""), scope="reply:write",
                                       agent_id=str(args.get("agent_id") or ""))
        call_id = str(args.get("call_id") or "")
        turn_id = str(args.get("turn_id") or "")
        if not call_id or not turn_id:
            raise McpError("必须带 call_id 与 turn_id", code=-32602)
        if self.service is None:
            return {"error": "服务未就绪"}
        return self.service.accept_reply(
            agent_id=grant.agent_id,
            call_id=call_id,
            turn_id=turn_id,
            text=str(args.get("text") or ""),
            speech_text=str(args.get("speech_text") or ""),
            done=bool(args.get("done", True)),
        )

    def _speak(self, args: dict[str, Any]) -> dict[str, Any]:
        grant = self.tickets.authorize(str(args.get("token") or ""), scope="speak:write",
                                       agent_id=str(args.get("agent_id") or ""))
        text = str(args.get("text") or "").strip()
        if not text:
            raise McpError("缺少 text", code=-32602)
        if self.service is None:
            return {"error": "服务未就绪"}
        return self.service.speak_for_agent(grant.agent_id, text)

    def _detach(self, args: dict[str, Any]) -> dict[str, Any]:
        token = str(args.get("token") or "")
        grant = self.tickets.authorize(token, scope="status:read")
        self.tickets.revoke(token)
        if self.service is not None:
            try:
                self.service.detach_agent(grant.agent_id)
            except Exception as exc:  # noqa: BLE001
                _log.warning("断开通道失败：%s", exc)
        return {"ok": True, "agent_id": grant.agent_id, "detached": True}


def _error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _version() -> str:
    from .. import __version__

    return __version__
