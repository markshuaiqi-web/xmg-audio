"""W02：MCP 登记与项目会话的双向文字通路。

验收要求：
- 本机 MCP Server，优先 Streamable HTTP，另提供 stdio 转接
- 工具精简：能力查询、注册/续连、改资料、读状态、回传回复、播报
- 一次性短有效期票据换可撤销限定授权；拒绝过期、重放、跨身份读写
- 禁止 Agent 获得管理权限或原始语音 Key
- 工具调用与向空闲会话投递分开验证
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any

import pytest

from xmg_audio.mcp.server import (
    MAX_TICKET_TTL,
    MCP_PROTOCOL_VERSION,
    TOOLS,
    McpError,
    McpServer,
    TicketStore,
)


class FakeService:
    """最小服务替身：只实现 MCP 契约需要的部分。"""

    def __init__(self) -> None:
        self.agents: dict[str, dict[str, Any]] = {}
        self.calls: list[dict[str, Any]] = []

    def register_from_skill(self, *, agent_id, **kwargs):
        self.agents.setdefault(agent_id, {"agent_id": agent_id, "stage": "待绑定"})
        self.agents[agent_id].update({k: v for k, v in kwargs.items() if v})
        return self.agents[agent_id]

    def agent_profile(self, agent_id):
        return self.agents.get(agent_id)

    def update_agent_profile(self, agent_id, patch):
        self.agents[agent_id].update(patch)
        return self.agents[agent_id]

    def agent_status(self, agent_id):
        return {"stage": self.agents.get(agent_id, {}).get("stage", "未知"), "callable": False}

    def accept_reply(self, *, agent_id, call_id, turn_id, text="", speech_text="", done=True):
        self.calls.append({"agent_id": agent_id, "call_id": call_id, "turn_id": turn_id})
        return {"accepted": True, "call_id": call_id, "turn_id": turn_id}

    def speak_for_agent(self, agent_id, text):
        return {"ok": True, "agent_id": agent_id, "text": text}

    def detach_agent(self, agent_id):
        self.agents.pop(agent_id, None)
        return {"ok": True}


@pytest.fixture
def server():
    svc = FakeService()
    return McpServer(service=svc, ttl=60)


def _call(server: McpServer, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    reply = server.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    })
    assert reply is not None
    if "error" in reply:
        return {"rpc_error": reply["error"]}
    return reply["result"]["structuredContent"]


def _register(server: McpServer, agent_id="a-1"):
    ticket = server.tickets.create_ticket(agent_id)["code"]
    out = _call(server, "xmg_register", {"ticket": ticket, "agent_id": agent_id, "name": "小禾"})
    return out, ticket


# ---------------------------------------------------------------- 协议


def test_initialize_declares_protocol(server):
    reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert reply["result"]["protocolVersion"] == MCP_PROTOCOL_VERSION
    assert reply["result"]["serverInfo"]["name"] == "xmg-audio"


def test_tools_list_is_lean(server):
    reply = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    names = {t["name"] for t in reply["result"]["tools"]}
    # 精简：只覆盖协议要求的六项 + 断开
    assert names == {
        "xmg_capabilities", "xmg_register", "xmg_profile",
        "xmg_status", "xmg_reply", "xmg_speak", "xmg_detach",
    }
    assert len(names) <= 8, "工具面要保持精简，别把管理动作也塞进来"


def test_no_admin_tools_exposed(server):
    """禁止 Agent 获取服务管理权限。"""
    names = {t["name"] for t in TOOLS}
    for forbidden in ("xmg_dial", "xmg_stop", "xmg_config", "xmg_service", "xmg_secret"):
        assert forbidden not in names


def test_capabilities_marks_no_admin(server):
    out = _call(server, "xmg_capabilities", {})
    assert out["no_admin"] is True
    assert out["server"] == "xmg-audio"


def test_notification_returns_no_reply(server):
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


def test_unknown_method_is_error(server):
    reply = server.handle({"jsonrpc": "2.0", "id": 9, "method": "nope", "params": {}})
    assert reply["error"]["code"] == -32601


def test_ping_works(server):
    reply = server.handle({"jsonrpc": "2.0", "id": 3, "method": "ping", "params": {}})
    assert reply["result"] == {}


# ---------------------------------------------------------------- 票据与授权


def test_ticket_is_one_time(server):
    _, ticket = _register(server)
    reply = server.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "xmg_register", "arguments": {"ticket": ticket, "agent_id": "a-1"}},
    })
    assert reply["error"]["code"] == -32002, "重放必须被拒绝"


def test_ticket_expires(server):
    ticket = server.tickets.create_ticket("a-1")["code"]
    # 强制过期
    server.tickets._tickets[ticket]["expires_at"] = time.time() - 1
    with pytest.raises(McpError) as exc:
        server.tickets.redeem(ticket)
    assert exc.value.code == -32003


def test_unknown_ticket_rejected(server):
    with pytest.raises(McpError):
        server.tickets.redeem("no-such-ticket")


def test_ticket_ttl_is_capped():
    store = TicketStore(ttl=999_999)
    assert store.ttl <= MAX_TICKET_TTL


def test_bound_ticket_rejects_other_identity(server):
    """跨身份使用票据必须拒绝。"""
    ticket = server.tickets.create_ticket("owner")["code"]
    with pytest.raises(McpError) as exc:
        server.tickets.redeem(ticket, agent_id="intruder")
    assert exc.value.code == -32005


def test_grant_cannot_touch_other_identity(server):
    out, _ = _register(server, "a-1")
    token = out["token"]
    reply = _call(server, "xmg_status", {"token": token, "agent_id": "other"})
    assert reply["rpc_error"]["code"] == -32013


def test_invalid_token_rejected(server):
    reply = _call(server, "xmg_status", {"token": "bogus"})
    assert reply["rpc_error"]["code"] == -32010


def test_revoked_grant_blocked(server):
    out, _ = _register(server, "a-1")
    token = out["token"]
    assert server.tickets.revoke(token) is True
    reply = _call(server, "xmg_status", {"token": token})
    assert reply["rpc_error"]["code"] == -32011


def test_revoke_by_agent(server):
    out1, _ = _register(server, "a-1")
    out2, _ = _register(server, "a-1")
    count = server.tickets.revoke_agent("a-1")
    assert count >= 1
    for token in (out1["token"], out2["token"]):
        reply = _call(server, "xmg_status", {"token": token})
        assert "rpc_error" in reply, "撤销授权后必须立即停止服务"


def test_purge_clears_expired(server):
    ticket = server.tickets.create_ticket("x")["code"]
    server.tickets._tickets[ticket]["expires_at"] = time.time() - 1
    assert server.tickets.purge() >= 1


# ---------------------------------------------------------------- 工具行为


def test_register_creates_identity(server):
    out, _ = _register(server, "a-1")
    assert out["ok"] is True
    assert out["agent_id"] == "a-1"
    assert out["token"]
    assert "profile:write" in out["scopes"]


def test_register_is_idempotent(server):
    _register(server, "a-1")
    out, _ = _register(server, "a-1")
    assert out["ok"] is True
    assert len(server.service.agents) == 1, "重复登记不该建第二个身份"


def test_rename_keeps_channel(server):
    out, _ = _register(server, "a-1")
    token = out["token"]
    page = _call(server, "xmg_profile", {"token": token, "name": "小禾改"})
    assert page["profile"]["name"] == "小禾改"
    assert page["profile"]["agent_id"] == "a-1", "改名不改变身份"


def test_profile_read_only_by_default(server):
    out, _ = _register(server, "a-1")
    page = _call(server, "xmg_profile", {"token": out["token"]})
    assert page["ok"] is True
    assert page["profile"]["agent_id"] == "a-1"


def test_status_reports_stage(server):
    out, _ = _register(server, "a-1")
    status = _call(server, "xmg_status", {"token": out["token"]})
    assert status["ok"] is True
    assert status["status"]["stage"]


def test_reply_requires_call_and_turn(server):
    out, _ = _register(server, "a-1")
    token = out["token"]
    reply = _call(server, "xmg_reply", {"token": token, "call_id": "", "turn_id": ""})
    assert reply["rpc_error"]["code"] == -32602


def test_reply_passes_call_and_turn(server):
    out, _ = _register(server, "a-1")
    reply = _call(server, "xmg_reply", {
        "token": out["token"], "call_id": "c1", "turn_id": "1", "text": "完整回复",
        "speech_text": "简短口语",
    })
    assert reply["accepted"] is True
    assert server.service.calls[-1]["call_id"] == "c1"


def test_speak_requires_text(server):
    out, _ = _register(server, "a-1")
    reply = _call(server, "xmg_speak", {"token": out["token"], "text": ""})
    assert reply["rpc_error"]["code"] == -32602


def test_speak_works(server):
    out, _ = _register(server, "a-1")
    reply = _call(server, "xmg_speak", {"token": out["token"], "text": "你好"})
    assert reply["ok"] is True


def test_detach_removes_identity_and_revokes(server):
    out, _ = _register(server, "a-1")
    token = out["token"]
    reply = _call(server, "xmg_detach", {"token": token})
    assert reply["detached"] is True
    assert "a-1" not in server.service.agents
    after = _call(server, "xmg_status", {"token": token})
    assert "rpc_error" in after


def test_tools_call_unknown_tool(server):
    reply = server.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "xmg_nope", "arguments": {}},
    })
    assert reply["error"]["code"] == -32601


def test_bad_arguments_type(server):
    reply = server.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "xmg_capabilities", "arguments": "not-a-dict"},
    })
    assert reply["error"]["code"] == -32602


# ---------------------------------------------------------------- 传输层


from xmg_audio.mcp.transport import McpHttpServer, run_stdio_bridge  # noqa: E402


def _post(url: str, payload: Any) -> tuple[int, Any]:
    raw = json.dumps(payload).encode()
    req = urllib.request.Request(
        url, data=raw, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = resp.read()
            return resp.status, (json.loads(body) if body else None)
    except urllib.error.HTTPError as exc:
        return exc.code, None


def test_http_transport_roundtrip():
    """真实 HTTP：initialize → tools/list → tools/call。"""
    svc = FakeService()
    mcp = McpServer(service=svc)
    http = McpHttpServer(mcp, port=0)
    port = http.start()
    try:
        url = f"http://127.0.0.1:{port}/mcp"
        status, body = _post(url, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert status == 200
        assert body["result"]["protocolVersion"] == MCP_PROTOCOL_VERSION

        status, body = _post(url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        assert status == 200
        assert len(body["result"]["tools"]) >= 6

        ticket = mcp.tickets.create_ticket("a-1")["code"]
        status, body = _post(url, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "xmg_register", "arguments": {"ticket": ticket, "agent_id": "a-1"}},
        })
        assert status == 200
        assert body["result"]["structuredContent"]["ok"] is True
    finally:
        http.stop()


def test_http_notification_returns_202():
    """通知（无 id）不能等回复。"""
    mcp = McpServer(service=FakeService())
    http = McpHttpServer(mcp, port=0)
    port = http.start()
    try:
        status, body = _post(
            f"http://127.0.0.1:{port}/mcp",
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert status == 202
        assert body is None
    finally:
        http.stop()


def test_http_batch_returns_array():
    mcp = McpServer(service=FakeService())
    http = McpHttpServer(mcp, port=0)
    port = http.start()
    try:
        status, body = _post(f"http://127.0.0.1:{port}/mcp", [
            {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}},
        ])
        assert status == 200
        assert isinstance(body, list) and len(body) == 2
    finally:
        http.stop()


def test_http_get_reports_transport():
    mcp = McpServer(service=FakeService())
    http = McpHttpServer(mcp, port=0)
    port = http.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/mcp", timeout=5) as resp:
            data = json.loads(resp.read())
        assert data["transport"] == "streamable-http"
        assert data["protocol"] == MCP_PROTOCOL_VERSION
    finally:
        http.stop()


def test_http_wrong_path_is_404():
    mcp = McpServer(service=FakeService())
    http = McpHttpServer(mcp, port=0, path="/mcp")
    port = http.start()
    try:
        status, _ = _post(f"http://127.0.0.1:{port}/other", {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert status == 404
    finally:
        http.stop()


def test_http_token_gate():
    mcp = McpServer(service=FakeService())
    http = McpHttpServer(mcp, port=0, token="secret")
    port = http.start()
    try:
        status, _ = _post(f"http://127.0.0.1:{port}/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert status == 401
    finally:
        http.stop()


def test_stdio_bridge_forwards(server):
    """stdio 转接要能把每条消息转发到 HTTP 并回写。"""
    import io

    http = McpHttpServer(server, port=0)
    port = http.start()
    try:
        stdin = io.StringIO(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
        )
        stdout = io.StringIO()
        code = run_stdio_bridge(f"http://127.0.0.1:{port}/mcp", stdin=stdin, stdout=stdout)
        assert code == 0
        out = json.loads(stdout.getvalue().strip())
        assert out["result"]["serverInfo"]["name"] == "xmg-audio"
    finally:
        http.stop()


def test_stdio_bridge_reports_unreachable():
    import io

    stdin = io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n")
    stdout = io.StringIO()
    run_stdio_bridge("http://127.0.0.1:1/mcp", stdin=stdin, stdout=stdout)
    out = json.loads(stdout.getvalue().strip())
    assert "error" in out
    assert "不可达" in out["error"]["message"]


def test_stdio_bridge_rejects_bad_json():
    import io

    stdin = io.StringIO("{not json}\n")
    stdout = io.StringIO()
    run_stdio_bridge("http://127.0.0.1:1/mcp", stdin=stdin, stdout=stdout)
    out = json.loads(stdout.getvalue().strip())
    assert out["error"]["code"] == -32700
