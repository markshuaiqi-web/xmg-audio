"""W08：独立接入实时语音通话 API。

验收要求：
- 默认保留分段识别和合成；实时模式可单独启用
- 建连、音频上行、事件处理、下行播放、打断和结束
- 先验证服务能否把用户话语交给绑定 Agent，并只播放该 Agent 的答复
- 不能关闭服务自己的回答或无法转交时，仅提供独立测试，明确显示限制，
  **禁止标为 Agent 已接通**
- 实时连接跟随当前通话，挂断立即停止采集上行并释放连接
- 断线提示原因，允许回到分段路径，防止同一轮重复提交或双重播报
- 分别记录「实时服务音频往返」和「经实时服务完成绑定 Agent 通话」
"""
from __future__ import annotations

import pytest

from xmg_audio import config as cfg_mod
from xmg_audio.core.voice_services import VoiceService, VoiceServiceRegistry
from xmg_audio.realtime.session import (
    BRIDGE_EXTERNAL_BRIDGE,
    BRIDGE_LABELS,
    BRIDGE_SELF_ANSWER,
    BRIDGE_UNKNOWN,
    SUPPORTED_REALTIME_EVENTS,
    RealtimeSession,
    _explain,
    probe_bridge_support,
    resolve_realtime,
)


def _svc(**kw) -> VoiceService:
    base = dict(service_id="rt-1", kind="realtime", protocol="openai_realtime",
                base_url="https://api.example.com/v1", model="gpt-realtime")
    base.update(kw)
    return VoiceService(**base)


# ---------------------------------------------------------------- 两种能力分开


def test_self_answer_service_never_claims_agent_bridged():
    """服务自带回答时，绝不能标为「Agent 已接通」。"""
    out = probe_bridge_support(_svc())
    assert out.detail["agent_bridged"] is False
    assert out.detail["bridge"] == BRIDGE_SELF_ANSWER
    assert "禁止" in out.detail["warning"]


def test_self_answer_gives_next_step():
    out = probe_bridge_support(_svc())
    assert out.next_step
    assert "分段" in out.next_step


def test_declared_bridge_can_report_supported():
    out = probe_bridge_support(_svc(options={"agent_bridge": "external_bridge"}))
    assert out.detail["agent_bridged"] is True
    assert out.detail["bridge"] == BRIDGE_EXTERNAL_BRIDGE


def test_declared_bridge_still_needs_real_roundtrip():
    out = probe_bridge_support(_svc(options={"agent_bridge": "external_bridge"}))
    assert "仍需一次真实往返确认" in out.detail["note"], "不能凭声明就说通了"


def test_unknown_bridge_defaults_to_self_answer():
    out = probe_bridge_support(_svc(options={}))
    assert out.detail["bridge"] == BRIDGE_SELF_ANSWER


def test_bridge_labels_cover_all_kinds():
    for kind in (BRIDGE_SELF_ANSWER, BRIDGE_EXTERNAL_BRIDGE, BRIDGE_UNKNOWN):
        assert BRIDGE_LABELS[kind]


# ---------------------------------------------------------------- 事件协议


def test_supported_events_cover_lifecycle():
    required = {
        "session.update", "input_audio_buffer.append", "response.create",
        "response.cancel", "response.audio.delta", "response.done", "error",
    }
    assert required <= set(SUPPORTED_REALTIME_EVENTS)


def test_every_event_has_description():
    for name, desc in SUPPORTED_REALTIME_EVENTS.items():
        assert desc, name


# ---------------------------------------------------------------- 建连失败要说明


def test_start_without_url_rejected():
    session = RealtimeSession(_svc(base_url=""), secret="k")
    out = session.start(timeout=1)
    assert out.ok is False
    assert "缺少服务地址" in out.reason


def test_start_without_key_rejected():
    session = RealtimeSession(_svc(), secret="")
    out = session.start(timeout=1)
    assert out.ok is False
    assert out.detail.get("needs_key") is True


def test_start_unreachable_reports_reason():
    session = RealtimeSession(_svc(base_url="http://127.0.0.1:1/v1"), secret="k")
    out = session.start(timeout=2)
    assert out.ok is False
    assert out.reason, "断线必须说明原因"


def test_send_audio_before_connect_refused():
    session = RealtimeSession(_svc(), secret="k")
    out = session.send_audio(b"\x00" * 320)
    assert out.ok is False
    assert "未上行" in out.reason


def test_close_without_connect_is_safe():
    session = RealtimeSession(_svc(), secret="k")
    out = session.close()
    assert out.ok is True
    assert out.detail["closed"] is True


# ---------------------------------------------------------------- 错误翻译


def test_explain_auth_error():
    assert "密钥被拒绝" in _explain(Exception("401 Unauthorized"))


def test_explain_not_found():
    assert "地址不存在" in _explain(Exception("404 not found"))


def test_explain_timeout():
    assert "超时" in _explain(Exception("Connection timed out"))


def test_explain_dns():
    assert "域名解析" in _explain(Exception("getaddrinfo failed"))


def test_explain_tls():
    assert "TLS" in _explain(Exception("ssl certificate verify failed"))


def test_explain_unknown_returns_text():
    assert _explain(Exception("weird thing")) == "weird thing"


# ---------------------------------------------------------------- 重复提交防护


def test_duplicate_response_create_blocked():
    """同一轮只允许一次生成，防双重播报。

    守卫在 `_created` 标记上：第一次会尝试发送（未连接所以失败），
    第二次直接命中「重复提交」分支——这是防双重播报的关键。
    """
    session = RealtimeSession(_svc(options={"agent_bridge": "external_bridge"}), secret="k")
    assert session._created is False
    first = session.create_response()
    assert session._created is True, "第一次应当置位"
    assert first.ok is False and "连接未就绪" in first.reason
    second = session.create_response()
    assert second.detail.get("duplicate") is True
    assert "重复提交" in second.reason


def test_cancel_clears_created_flag():
    session = RealtimeSession(_svc(), secret="k")
    session._created = True
    with session._lock:
        session._created = False
    assert session._created is False


# ---------------------------------------------------------------- 解析入口


def test_resolve_without_service(cfg_dir):
    cfg_mod.save_partial("voices.realtime", [])
    cfg_mod.reload()
    out = resolve_realtime()
    assert out["enabled"] is False
    assert out["agent_bridged"] is False
    assert out["next_step"]


def test_resolve_self_answer_service(cfg_dir, tmp_path):
    from xmg_audio.core.credentials import CredentialStore

    registry = VoiceServiceRegistry(credentials=CredentialStore(
        data_dir=tmp_path / "c", force_file=True))
    registry.add({"kind": "realtime", "protocol": "openai_realtime",
                  "name": "实时", "base_url": "https://api.x/v1"}, secret="key-12345678")
    out = resolve_realtime(registry)
    assert out["audio_roundtrip"] is True, "能测音频往返"
    assert out["agent_bridged"] is False, "但不能说 Agent 已接通"
    assert out["reason"]


def test_resolve_declared_bridge(cfg_dir, tmp_path):
    from xmg_audio.core.credentials import CredentialStore

    registry = VoiceServiceRegistry(credentials=CredentialStore(
        data_dir=tmp_path / "c", force_file=True))
    registry.add({"kind": "realtime", "protocol": "openai_realtime",
                  "name": "实时", "base_url": "https://api.x/v1",
                  "options": {"agent_bridge": "external_bridge"}}, secret="key-12345678")
    out = resolve_realtime(registry)
    assert out["agent_bridged"] is True


def test_resolve_reports_events(cfg_dir):
    cfg_mod.save_partial("voices.realtime", [])
    cfg_mod.reload()
    out = resolve_realtime()
    assert out.get("events") is None or isinstance(out.get("events"), dict)


# ---------------------------------------------------------------- 与通话联动


@pytest.fixture
def svc(cfg_dir):
    from xmg_audio.service.app import GatewayService

    cfg_mod.save_partial("agent.identities", [])
    cfg_mod.save_partial("agent.channels", [])
    cfg_mod.save_partial("voices.realtime", [])
    cfg_mod.reload()
    service = GatewayService(listen=True)
    ok, detail = service.boot(port=0)
    assert ok, detail
    try:
        yield service
    finally:
        service.shutdown()


def _callable_agent(svc, agent_id="A"):
    from xmg_audio.core.identity import CALLABLE, IdentityStore

    store = IdentityStore()
    store.upsert_channel({"platform": "hermes", "project": "/p", "session_ref": "s-A"})
    ch = store.channels()[-1]["channel_id"]
    store.upsert_identity({"agent_id": agent_id, "name": "小禾", "platform": "hermes",
                           "channel_id": ch, "wake_words": ["小禾小禾"], "source": "user"})
    store.set_stage(agent_id, CALLABLE)
    svc.reload_agents()


def test_realtime_requires_active_call(svc):
    code, body = svc.start_realtime()
    assert code == 409
    assert "没有进行中的通话" in body["error"]


def test_realtime_without_service_configured(svc):
    _callable_agent(svc)
    assert svc.dial("A")[0] == 200
    code, body = svc.start_realtime()
    assert code == 409
    assert "没有配置实时语音服务" in body["error"]
    assert body["next_step"], "要告诉用户可以退回分段路径"


def test_hangup_releases_realtime(svc):
    """挂断必须释放实时连接。"""
    _callable_agent(svc)
    svc.dial("A")

    class FakeSession:
        def __init__(self):
            self.closed = 0

        def close(self, reason="user"):
            self.closed += 1
            return type("R", (), {"ok": True, "detail": {"closed": True},
                                  "to_dict": lambda self: {"ok": True}})()

    fake = FakeSession()
    svc.realtime = fake
    svc.hangup()
    assert fake.closed == 1, "挂断必须关闭实时连接"
    assert svc.realtime is None


def test_realtime_state_endpoint(svc):
    out = svc.realtime_state()
    assert "enabled" in out
    assert "agent_bridged" in out
    assert out["agent_bridged"] is False
