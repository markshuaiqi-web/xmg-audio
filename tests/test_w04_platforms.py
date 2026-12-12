"""W04：按平台验证实际能力。

本文件覆盖**网关侧**的可验证逻辑（阶段推进、回复归属、迟到与重复丢弃）。
真实宿主收发另见 docs/progress.md 里 W04 的真机证据块——
那部分不能由单测代替，也不在本文件里假装通过。
"""
from __future__ import annotations

import json

import pytest

from xmg_audio.core.identity import CALLABLE, IdentityStore


@pytest.fixture
def svc(cfg_dir, monkeypatch):
    """真实 GatewayService（端口 0），不接音频。"""
    from xmg_audio.service.app import GatewayService

    service = GatewayService(listen=True)
    ok, detail = service.boot(port=0)
    assert ok, detail
    try:
        yield service
    finally:
        service.shutdown()


def _register(svc, agent_id="a-1", *, session="sess-A", platform="hermes"):
    svc.register_from_skill(
        agent_id=agent_id, name="小禾", platform=platform,
        project="/proj", session_ref=session, wake_words=["小禾小禾"],
    )
    return IdentityStore().by_id(agent_id)


# ---------------------------------------------------------------- 阶段推进


def test_register_with_session_goes_to_verifying(svc):
    identity = _register(svc)
    assert identity["stage"] == "验证中"
    assert identity["channel_id"], "有会话就该建通道"


def test_register_without_session_goes_to_connecting(svc):
    identity = _register(svc, session="")
    assert identity["stage"] in ("待连接", "待绑定")
    assert not identity["channel_id"]


def test_reconnect_does_not_downgrade_verified(svc):
    """重连不能把已验证的身份打回待授权（真实 bug）。"""
    _register(svc)
    IdentityStore().set_stage("a-1", CALLABLE)
    _register(svc)  # 重连
    assert IdentityStore().by_id("a-1")["stage"] == CALLABLE


def test_reconnect_does_not_revive_disabled(svc):
    _register(svc)
    IdentityStore().set_stage("a-1", CALLABLE)
    IdentityStore().set_enabled("a-1", False)
    _register(svc)
    assert IdentityStore().by_id("a-1")["stage"] == "停用"


def test_reconnect_does_not_clear_failed(svc):
    _register(svc)
    IdentityStore().set_stage("a-1", "失败", note="回包超时")
    _register(svc)
    assert IdentityStore().by_id("a-1")["stage"] == "失败"


def test_mark_verified_requires_channel(svc):
    _register(svc, session="")
    with pytest.raises(ValueError):
        svc.mark_verified("a-1")


def test_mark_verified_succeeds_with_channel(svc):
    _register(svc)
    updated = svc.mark_verified("a-1")
    assert updated["stage"] == CALLABLE


def test_agents_view_carries_reason_and_next_step(svc):
    _register(svc)
    item = svc.agents()[0]
    assert item["reason"], "每个阶段都要说明为什么停在这"
    assert item["next_step"], "还要说明下一步"
    assert item["session_ref"] == "sess-A"
    assert item["project"] == "/proj"


# ---------------------------------------------------------------- 单通话与归属


def test_dial_requires_callable(svc):
    _register(svc)
    code, body = svc.dial("a-1")
    assert code == 409
    text = json.dumps(body, ensure_ascii=False)
    assert "不可通话" in text or "还不可通话" in text
    assert body.get("next_step"), "拒绝时要告诉用户下一步"


def test_dial_reads_live_state_not_cache(svc):
    """配置被外部改过后，dial 必须读到最新阶段（真实 bug）。"""
    _register(svc)
    IdentityStore().set_stage("a-1", CALLABLE)
    # 不调用 reload_agents，模拟缓存落后
    code, body = svc.dial("a-1")
    assert code == 200, body


def test_only_one_call(svc):
    _register(svc)
    IdentityStore().set_stage("a-1", CALLABLE)
    assert svc.dial("a-1")[0] == 200
    code, body = svc.dial("a-1")
    assert code == 409
    assert body.get("in_call") is True


def test_hangup_is_idempotent(svc):
    svc.hangup()
    svc.hangup()
    assert svc.state()["call"] is None


# ---------------------------------------------------------------- 回复归属


def _open_call(svc):
    _register(svc)
    IdentityStore().set_stage("a-1", CALLABLE)
    code, body = svc.dial("a-1")
    assert code == 200, body
    return body["call"]["call_id"]


def test_reply_accepted_for_current_call(svc):
    cid = _open_call(svc)
    out = svc.accept_reply(agent_id="a-1", call_id=cid, turn_id="0",
                           text="完整回复", speech_text="口语")
    assert out["accepted"] is True
    assert out["speech"] == "口语"


def test_duplicate_turn_rejected(svc):
    """同一轮只能回一次，否则会双重播报。"""
    cid = _open_call(svc)
    svc.accept_reply(agent_id="a-1", call_id=cid, turn_id="0", text="一")
    again = svc.accept_reply(agent_id="a-1", call_id=cid, turn_id="0", text="重复")
    assert again["accepted"] is False
    assert again["reason"] in ("duplicate_turn", "stale_turn"), again["reason"]


def test_wrong_call_rejected(svc):
    """旧通话的迟到回传不能被接受。"""
    assert _open_call(svc)
    out = svc.accept_reply(agent_id="a-1", call_id="old-call", turn_id="1", text="迟到")
    assert out["accepted"] is False
    assert out["reason"] == "stale_call"


def test_wrong_agent_rejected(svc):
    """别的身份不能往这通电话里塞回复。"""
    cid = _open_call(svc)
    out = svc.accept_reply(agent_id="intruder", call_id=cid, turn_id="0", text="插话")
    assert out["accepted"] is False
    assert out["reason"] == "wrong_agent"


def test_reply_after_hangup_rejected(svc):
    """挂断后的迟到回复必须丢弃，并说明是「已挂断」而非「没有通话」。"""
    cid = _open_call(svc)
    assert cid
    svc.hangup()
    out = svc.accept_reply(agent_id="a-1", call_id=cid, turn_id="0", text="挂断后")
    assert out["accepted"] is False
    assert out["reason"] == "call_closed"


def test_reply_without_call_rejected(svc):
    _register(svc)
    out = svc.accept_reply(agent_id="a-1", call_id="x", turn_id="0", text="无通话")
    assert out["accepted"] is False


# ---------------------------------------------------------------- 平台能力声明


def test_verify_refuses_without_hermes_channel(svc):
    """**仍然保留的拒绝场景**：没有 Hermes 通道的身份不能说验证通过。

    F01 起 `verify_roundtrip` 已实现；但只对 platform=hermes 且绑定了会话的
    身份可用。其它平台明确拒绝，不假装通过。
    """
    _register(svc, platform="dsh_next")  # 非 hermes 平台
    assert hasattr(svc, "verify_roundtrip"), "F01 必须实现验证器"
    result = svc.verify_roundtrip("a-1")
    assert result["ok"] is False
    assert result["kind"] == "no_channel"
    assert IdentityStore().by_id("a-1")["stage"] != CALLABLE


def test_verify_refuses_when_host_offline(svc):
    """宿主离线时验证必须失败并说明原因，不能靠登记冒充通过。"""
    _register(svc, platform="hermes", session="sess-x")
    channel = svc._channel_for("a-1")
    assert channel is not None
    # 指向一个不存在的桥目录：插件不会轮询
    from xmg_audio.channels.hermes import HermesChannel

    svc._channels["a-1"] = HermesChannel(
        agent_id="a-1", bridge_dir=svc.store and "/tmp/xmg-offline-bridge",
        bound_session="sess-x",
    )
    result = svc.verify_roundtrip("a-1")
    assert result["ok"] is False
    assert result["kind"] in ("offline", "no_session")
    assert result["detail"]


def test_speak_rejects_unknown_agent(svc):
    """**保留的拒绝场景**：未知身份不能播报。"""
    out = svc.speak_for_agent("nobody", "你好")
    assert out["ok"] is False
    assert "未知身份" in out["detail"]


def test_speak_rejects_empty_text(svc):
    _register(svc)
    out = svc.speak_for_agent("a-1", "   ")
    assert out["ok"] is False


def test_speak_works_for_registered_agent(svc):
    """F01 成功路径：已登记身份可以真的走播报流程。"""
    _register(svc)
    out = svc.speak_for_agent("a-1", "你好，这是一次播报测试")
    assert out["ok"] is True
    assert out["agent_id"] == "a-1"
    # 播报过的文本要进守卫，避免被当成用户输入
    assert svc.playback_guard.last_spoken


def test_platform_label_is_kept(svc):
    _register(svc, platform="dsh_next")
    assert svc.agents()[0]["platform"] == "dsh_next"


def test_two_platforms_coexist(svc):
    _register(svc, "hermes-A", platform="hermes", session="h-A")
    _register(svc, "dsh-B", platform="dsh_next", session="d-B")
    agents = svc.agents()
    assert len(agents) == 2
    by_id = {a["agent_id"]: a for a in agents}
    assert by_id["hermes-A"]["session_ref"] == "h-A"
    assert by_id["dsh-B"]["session_ref"] == "d-B"
    assert by_id["hermes-A"]["channel_id"] != by_id["dsh-B"]["channel_id"]


def test_same_platform_two_sessions_isolated(svc):
    _register(svc, "h-1", platform="hermes", session="s1")
    _register(svc, "h-2", platform="hermes", session="s2")
    ids = {a["agent_id"]: a["channel_id"] for a in svc.agents()}
    assert ids["h-1"] != ids["h-2"]
