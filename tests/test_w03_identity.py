"""W03：登记身份，绑定唯一项目会话。

验收要求：
- 从空数据经真实入口完成登记，无需手改 YAML
- 中断恢复、凭证失效、离线重连、重复注册、重启、解绑和撤销
- 验证成功要能关联实际目标与对应回复
- 已安装但 ready=false、会话为空或回包超时都不能显示可通话
- 旧配置只提供用户主动触发的导入预览
"""
from __future__ import annotations

import pytest

from xmg_audio import config as cfg_mod
from xmg_audio.core.identity import (
    CALLABLE,
    STAGES,
    TERMINAL_STAGES,
    IdentityStore,
    make_channel_id,
    preview_legacy_import,
    stage_meta,
)


@pytest.fixture
def store(cfg_dir):
    """独立配置目录 + 空身份表。"""
    cfg_mod.save_partial("agent.identities", [])
    cfg_mod.save_partial("agent.channels", [])
    cfg_mod.reload()
    return IdentityStore()


def _register(store, agent_id="hermes-A", *, platform="hermes", project="/proj", session="sess-A"):
    channel = None
    if platform and session:
        channel = store.upsert_channel({
            "platform": platform, "project": project, "session_ref": session,
        })
    identity = store.upsert_identity({
        "agent_id": agent_id,
        "name": "小禾",
        "platform": platform,
        "channel_id": channel["channel_id"] if channel else "",
        "wake_words": ["小禾小禾"],
    })
    return identity, channel


# ---------------------------------------------------------------- 阶段模型


def test_stage_sequence_is_defined():
    assert STAGES == ("待授权", "待连接", "待绑定", "验证中", "可通话")
    assert CALLABLE == "可通话"
    for terminal in ("仅工具", "离线", "停用", "过期", "失败"):
        assert terminal in TERMINAL_STAGES


def test_every_stage_has_reason_and_next_step():
    for stage in STAGES + TERMINAL_STAGES:
        reason, next_step = stage_meta(stage)
        assert reason, f"{stage} 缺原因说明"
        if stage != CALLABLE:
            assert next_step, f"{stage} 缺下一步"


def test_unknown_stage_falls_back_safely():
    reason, next_step = stage_meta("天知道")
    assert "未知" in reason
    assert next_step


# ---------------------------------------------------------------- 通道标识


def test_channel_id_distinguishes_sessions_in_same_project():
    """项目路径不足以区分多个聊天——这是任务卡明确点出的坑。"""
    a = make_channel_id("hermes", "/proj", "sess-A")
    b = make_channel_id("hermes", "/proj", "sess-B")
    assert a != b, "同一项目不同会话必须得到不同通道"


def test_channel_id_distinguishes_platforms():
    assert make_channel_id("hermes", "/p", "s") != make_channel_id("dsh_next", "/p", "s")


def test_channel_id_is_stable():
    assert make_channel_id("hermes", "/p", "s") == make_channel_id("hermes", "/p", "s")


# ---------------------------------------------------------------- 登记


def test_register_from_empty_creates_channel_and_identity(store):
    identity, channel = _register(store)
    assert channel is not None
    assert identity["channel_id"] == channel["channel_id"]
    assert channel["session_ref"] == "sess-A"
    assert store.by_id("hermes-A") is not None


def test_register_writes_to_yaml_not_memory_only(store):
    _register(store)
    cfg = cfg_mod.reload()
    assert len(cfg.agent.identities) == 1
    assert len(cfg.agent.channels) == 1
    raw = cfg_mod._default_config_path().read_text(encoding="utf-8")
    assert "hermes-A" in raw
    assert "sess-A" in raw


def test_register_without_session_stays_unbound(store):
    """只有平台、没有会话 → 不能声称已绑定。"""
    identity, channel = _register(store, session="")
    assert channel is None
    assert identity["channel_id"] == ""
    store.set_stage("hermes-A", "待连接")
    assert store.by_id("hermes-A")["channel_id"] == ""


def test_duplicate_register_is_idempotent(store):
    _register(store)
    _register(store)
    _register(store)
    assert len(store.identities()) == 1
    assert len(store.channels()) == 1


def test_rename_keeps_channel(store):
    _register(store)
    before = store.by_id("hermes-A")
    store.upsert_identity({**before, "name": "小禾改名", "source": "user"})
    after = store.by_id("hermes-A")
    assert after["name"] == "小禾改名"
    assert after["channel_id"] == before["channel_id"], "改名不得丢通道"
    assert after["agent_id"] == "hermes-A"


def test_user_edit_not_overwritten_by_reconnect(store):
    """用户修改优先，重连不得覆盖。

    来源要分清：WebUI 编辑用 source="user"，Skill 重连用 source="agent"。
    """
    _register(store)
    store.upsert_identity({"agent_id": "hermes-A", "name": "我改的名字", "source": "user"})
    # 重连时 Agent 又报了旧名字
    store.upsert_identity({"agent_id": "hermes-A", "name": "Agent 报的旧名", "source": "agent"})
    assert store.by_id("hermes-A")["name"] == "我改的名字"


def test_agent_can_fill_unlocked_fields(store):
    """用户没碰过的字段，Agent 重连时可以补上。"""
    _register(store)
    store.upsert_identity({"agent_id": "hermes-A", "voice_id": "edge:zh-CN-YunxiNeural",
                           "source": "agent"})
    assert store.by_id("hermes-A")["voice_id"] == "edge:zh-CN-YunxiNeural"


def test_user_edit_marks_field_locked(store):
    _register(store)
    store.upsert_identity({"agent_id": "hermes-A", "name": "锁定名", "source": "user"})
    assert "name" in store.by_id("hermes-A")["user_locked"]


def test_same_platform_two_sessions_are_isolated(store):
    _register(store, "hermes-A", session="sess-A")
    _register(store, "hermes-B", session="sess-B")
    a = store.by_id("hermes-A")
    b = store.by_id("hermes-B")
    assert a["channel_id"] != b["channel_id"]
    assert store.channel_of("hermes-A")["session_ref"] == "sess-A"
    assert store.channel_of("hermes-B")["session_ref"] == "sess-B"


# ---------------------------------------------------------------- 可通话门槛


def test_new_identity_is_not_callable(store):
    identity, _ = _register(store)
    assert identity["stage"] != CALLABLE
    assert store.callable_identities() == []


def test_pending_stage_blocks_wake(store):
    _register(store)
    store.set_stage("hermes-A", "待绑定")
    assert store.by_wake_word("小禾小禾") is None, "未就绪不能被唤醒"


def test_only_callable_can_be_woken(store):
    _register(store)
    store.set_stage("hermes-A", CALLABLE)
    assert store.by_wake_word("小禾小禾")["agent_id"] == "hermes-A"


def test_stage_change_requires_existing(store):
    with pytest.raises(KeyError):
        store.set_stage("nope", CALLABLE)


def test_disabled_identity_is_not_callable(store):
    _register(store)
    store.set_stage("hermes-A", CALLABLE)
    store.set_enabled("hermes-A", False)
    assert store.callable_identities() == []
    assert store.by_wake_word("小禾小禾") is None


def test_reenable_restores(store):
    _register(store)
    store.set_stage("hermes-A", CALLABLE)
    store.set_enabled("hermes-A", False)
    store.set_enabled("hermes-A", True)
    assert store.callable_identities() != []


# ---------------------------------------------------------------- 中断恢复


def test_state_survives_reload(store):
    """进程重启后身份与阶段都在（不靠内存）。"""
    _register(store)
    store.set_stage("hermes-A", "验证中")
    fresh = IdentityStore()
    assert fresh.by_id("hermes-A")["stage"] == "验证中"
    assert fresh.channel_of("hermes-A")["session_ref"] == "sess-A"


def test_failed_stage_is_recorded_with_reason(store):
    _register(store)
    store.set_stage("hermes-A", "失败", note="回包超时")
    restored = IdentityStore().by_id("hermes-A")
    assert restored["stage"] == "失败"
    assert "超时" in restored["note"]


def test_expired_credential_stage(store):
    _register(store)
    store.set_stage("hermes-A", "过期", note="票据过期")
    assert IdentityStore().by_id("hermes-A")["stage"] == "过期"
    assert store.callable_identities() == []


def test_offline_then_reconnect(store):
    _register(store)
    store.set_stage("hermes-A", CALLABLE)
    store.set_stage("hermes-A", "离线")
    assert store.callable_identities() == []
    store.set_stage("hermes-A", CALLABLE)
    assert store.callable_identities() != []


# ---------------------------------------------------------------- 解绑与撤销


def test_remove_identity_keeps_nothing_in_gateway(store):
    _register(store)
    assert store.remove("hermes-A") is True
    assert store.by_id("hermes-A") is None
    assert store.channels() == [], "解绑未被引用的通道也要清掉"


def test_remove_keeps_channel_used_by_others(store):
    _register(store, "hermes-A", session="sess-X")
    cid = store.by_id("hermes-A")["channel_id"]
    store.upsert_identity({"agent_id": "hermes-B", "channel_id": cid, "name": "乙"})
    store.remove("hermes-A")
    assert any(c["channel_id"] == cid for c in store.channels()), "别人还在用的通道不能删"


def test_remove_unknown_is_false(store):
    assert store.remove("nope") is False


def test_remove_does_not_touch_host_session(store):
    """移除绑定只删网关侧关联——不能动宿主会话（这里用「通道外的字段」间接证明）。"""
    _register(store)
    store.remove("hermes-A")
    assert store.identities() == []
    # 宿主侧数据不在我们这里：证明网关没有删除动作可做
    assert not hasattr(store, "delete_host_session")


# ---------------------------------------------------------------- 坏数据


def test_broken_identity_record_is_skipped(store):
    cfg_mod.save_partial("agent.identities", [
        {"agent_id": "good", "name": "好的", "stage": CALLABLE},
        {"name": "没有 id"},
        "不是字典",
    ])
    cfg_mod.reload()
    items = store.identities()
    assert [i["agent_id"] for i in items] == ["good"]


def test_unknown_stage_normalized_to_failed(store):
    cfg_mod.save_partial("agent.identities", [
        {"agent_id": "a", "stage": "天知道"},
    ])
    cfg_mod.reload()
    assert store.by_id("a")["stage"] == "失败"


# ---------------------------------------------------------------- 旧配置导入预览


def test_legacy_import_preview_is_non_destructive(store):
    legacy = {"agent": {"profiles": {
        "hermes_desktop": {"type": "hermes_desktop", "label": "Hermes"},
        "dsh_headless": {"type": "dsh_headless", "label": "DSH"},
        "hermes_router": {"type": "router", "label": "Router"},
    }}}
    before = cfg_mod._default_config_path().read_text(encoding="utf-8")
    preview = preview_legacy_import(legacy)
    after = cfg_mod._default_config_path().read_text(encoding="utf-8")

    assert before == after, "预览不得写文件"
    assert preview["count"] == 1, "内部兜底不导入"
    assert preview["candidates"][0]["platform"] == "hermes"
    assert preview["candidates"][0]["stage"] == "待授权", "导入不自动变可通话"


def test_legacy_import_never_marks_callable():
    legacy = {"agent": {"profiles": {
        "a": {"type": "hermes_desktop"}, "b": {"type": "dsh_desktop"},
    }}}
    preview = preview_legacy_import(legacy)
    assert all(c["stage"] != CALLABLE for c in preview["candidates"])


# ---------------------------------------------------------------- 通话归属


def test_single_call_and_stale_end(store):
    _register(store)
    store.set_stage("hermes-A", CALLABLE)
    ident = store.by_id("hermes-A")
    call = store.begin_call(ident)
    assert call is not None
    assert store.begin_call(ident) is None, "同一时间只能一通"
    assert store.end_call("别的 call") is False, "旧事件不得挂断新通话"
    assert store.end_call(call.call_id) is True


def test_turn_ids_are_unique(store):
    _register(store)
    store.set_stage("hermes-A", CALLABLE)
    call = store.begin_call(store.by_id("hermes-A"))
    ids = {call.next_turn() for _ in range(5)}
    assert len(ids) == 5


def test_cannot_call_non_callable(store):
    _register(store)
    assert store.begin_call(store.by_id("hermes-A")) is None


# ---------------------------------------------------------------- 停用/启用不得伪造可通话


def test_enable_after_disable_does_not_fake_callable(store):
    """登记了但没验证过，停用再启用不能变成可通话（W03 硬要求）。"""
    _register(store)
    store.set_stage("hermes-A", "验证中")
    store.set_enabled("hermes-A", False)
    restored = store.set_enabled("hermes-A", True)
    assert restored["stage"] != CALLABLE, "没验证过的身份不能因为启用就可通话"
    assert store.callable_identities() == []


def test_enable_restores_previous_callable(store):
    """验证通过的身份停用再启用，回到可通话。"""
    _register(store)
    store.set_stage("hermes-A", CALLABLE)
    store.set_enabled("hermes-A", False)
    assert store.callable_identities() == []
    restored = store.set_enabled("hermes-A", True)
    assert restored["stage"] == CALLABLE


def test_disable_from_terminal_stage_keeps_sane_restore(store):
    _register(store)
    store.set_stage("hermes-A", "失败")
    store.set_enabled("hermes-A", False)
    restored = store.set_enabled("hermes-A", True)
    assert restored["stage"] == "待连接", "从失败态启用应重新走连接，不能直接可通话"


def test_admin_edit_uses_user_source(store):
    """WebUI 编辑必须标记为用户来源，否则重连会被覆盖。"""
    _register(store)
    store.upsert_identity({"agent_id": "hermes-A", "name": "用户改的", "source": "user"})
    store.upsert_identity({"agent_id": "hermes-A", "name": "重连报的", "source": "agent"})
    assert store.by_id("hermes-A")["name"] == "用户改的"
