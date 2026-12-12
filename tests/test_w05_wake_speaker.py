"""W05：每个 Agent 独立唤醒，用户声纹统一管理。

验收要求：
- 从 WebUI 和 Skill 各登记一个身份，实说不同唤醒词命中对应会话
- 改词无需重启，旧词失效
- 冲突不覆盖原配置
- 覆盖非本人、静音、误唤醒、离线目标和重启后恢复
- 声纹启用后未录入/验证失败/模型不可用**禁止绕过**
"""
from __future__ import annotations

import numpy as np
import pytest

from xmg_audio import config as cfg_mod
from xmg_audio.core.identity import CALLABLE, IdentityStore
from xmg_audio.core.speaker import (
    MAX_THRESHOLD,
    MIN_THRESHOLD,
    SpeakerGate,
)
from xmg_audio.core.wake_routing import (
    WakeRouter,
    build_wake_table,
    validate_wake_words,
)


@pytest.fixture
def store(cfg_dir):
    cfg_mod.save_partial("agent.identities", [])
    cfg_mod.save_partial("agent.channels", [])
    cfg_mod.reload()
    return IdentityStore()


def _agent(store, agent_id, name, words, *, stage=CALLABLE, enabled=True, tool_only=False):
    store.upsert_channel({"platform": "hermes", "project": "/p", "session_ref": f"s-{agent_id}"})
    ch = store.channels()[-1]["channel_id"]
    item = store.upsert_identity({
        "agent_id": agent_id, "name": name, "platform": "hermes",
        "channel_id": ch, "wake_words": words, "source": "user",
    })
    store.set_stage(agent_id, stage)
    if not enabled:
        store.set_enabled(agent_id, False)
    if tool_only:
        # tool_only 是通道属性，标在通道上
        channels = store.channels()
        for ch in channels:
            if ch["channel_id"] == item["channel_id"]:
                ch["tool_only"] = True
        cfg_mod.save_partial("agent.channels", channels)
        cfg_mod.reload()
    return item


# ---------------------------------------------------------------- 词表构建


def test_two_agents_get_separate_words(store):
    _agent(store, "hermes-A", "小禾", ["小禾小禾"])
    _agent(store, "dsh-B", "小深", ["小深小深"])
    plan = build_wake_table(store.identities(), channels=store.channels())
    assert plan.ok
    assert set(plan.routes) == {"小禾小禾", "小深小深"}
    assert plan.routes["小禾小禾"] == "hermes-A"
    assert plan.routes["小深小深"] == "dsh-B"


def test_non_callable_agent_excluded(store):
    _agent(store, "hermes-A", "小禾", ["小禾小禾"], stage="验证中")
    plan = build_wake_table(store.identities(), channels=store.channels())
    assert not plan.ok
    assert "没有可唤醒" in plan.error


def test_disabled_agent_excluded(store):
    _agent(store, "hermes-A", "小禾", ["小禾小禾"], enabled=False)
    plan = build_wake_table(store.identities(), channels=store.channels())
    assert not plan.ok


def test_tool_only_agent_excluded(store):
    """只调用工具的身份不能语音唤醒。"""
    _agent(store, "hermes-A", "小禾", ["小禾小禾"], tool_only=True)
    plan = build_wake_table(store.identities(), channels=store.channels())
    assert not plan.ok
    assert "没有可唤醒" in plan.error


def test_agent_without_words_warns(store):
    _agent(store, "hermes-A", "小禾", [])
    plan = build_wake_table(store.identities(), channels=store.channels())
    assert any("没有专属唤醒词" in w for w in plan.warnings)


def test_duplicate_across_agents_blocks(store):
    """同一个词不能属于两个 Agent（否则识别器分不开）。"""
    _agent(store, "hermes-A", "小禾", ["同一个词"])
    _agent(store, "dsh-B", "小深", ["同一个词"])
    plan = build_wake_table(store.identities(), channels=store.channels())
    assert not plan.ok
    assert plan.problems["duplicate"]


def test_short_word_only_warns(store):
    _agent(store, "hermes-A", "小禾", ["小禾"])
    plan = build_wake_table(store.identities(), channels=store.channels())
    assert plan.ok, "短词只提示，不阻止"
    assert any("误唤醒" in w for w in plan.warnings)


def test_aliases_allowed(store):
    """一个身份可以有多条别名。"""
    _agent(store, "hermes-A", "小禾", ["小禾小禾", "禾禾"])
    plan = build_wake_table(store.identities(), channels=store.channels())
    assert plan.ok
    assert len(plan.routes) == 2


# ---------------------------------------------------------------- 路由解析


def test_route_resolves_to_right_agent(store):
    _agent(store, "hermes-A", "小禾", ["小禾小禾"])
    _agent(store, "dsh-B", "小深", ["小深小深"])
    router = WakeRouter()
    a = router.resolve("小禾小禾")
    b = router.resolve("小深小深")
    assert a.matched and a.agent_id == "hermes-A"
    assert b.matched and b.agent_id == "dsh-B"
    assert a.agent_id != b.agent_id, "两个词必须拨到不同身份"


def test_unknown_word_does_not_match(store):
    _agent(store, "hermes-A", "小禾", ["小禾小禾"])
    out = WakeRouter().resolve("完全没听过")
    assert not out.matched
    assert "不是任何助手" in out.reason


def test_empty_word_does_not_match(store):
    out = WakeRouter().resolve("")
    assert not out.matched


def test_ambiguous_word_blocked(store):
    _agent(store, "hermes-A", "小禾", ["同名词"])
    _agent(store, "dsh-B", "小深", ["同名词"])
    out = WakeRouter().resolve("同名词")
    assert not out.matched
    assert "无法区分" in out.reason
    assert len(out.candidates) == 2


def test_not_callable_agent_not_routed(store):
    _agent(store, "hermes-A", "小禾", ["小禾小禾"], stage="验证中")
    out = WakeRouter().resolve("小禾小禾")
    assert not out.matched
    assert "不可通话" in out.reason


def test_route_ignores_global_active(store):
    """路由只看词，不看任何全局默认 Agent。"""
    _agent(store, "hermes-A", "小禾", ["小禾小禾"])
    _agent(store, "dsh-B", "小深", ["小深小深"])
    cfg_mod.save_partial("agent.prefers", "dsh-B")  # 随便塞一个干扰键
    cfg_mod.reload()
    out = WakeRouter().resolve("小禾小禾")
    assert out.agent_id == "hermes-A", "不能因为某个全局设置就改拨"


def test_normalized_word_matches(store):
    """带空格/标点的说法也要能命中。"""
    _agent(store, "hermes-A", "小禾", ["小禾小禾"])
    assert WakeRouter().resolve("小禾 小禾").matched


# ---------------------------------------------------------------- 热更新


def test_apply_writes_table_and_switches_routes(store, tmp_path):
    _agent(store, "hermes-A", "小禾", ["小禾小禾"])
    kw = tmp_path / "keywords.txt"
    router = WakeRouter(keywords_file=kw)
    plan = router.apply()
    assert plan.ok
    assert kw.is_file()
    assert "@小禾小禾" in kw.read_text(encoding="utf-8")
    assert router.routes == {"小禾小禾": "hermes-A"}


def test_change_word_takes_effect_without_restart(store, tmp_path):
    """改词无需重启，旧词失效。"""
    _agent(store, "hermes-A", "小禾", ["旧词旧词"])
    router = WakeRouter(keywords_file=tmp_path / "kw.txt")
    assert router.apply().ok
    assert router.resolve("旧词旧词").matched

    item = store.by_id("hermes-A")
    store.upsert_identity({**item, "wake_words": ["新词新词"], "source": "user"})
    assert router.apply().ok
    assert router.resolve("旧词旧词").matched is False, "旧词必须失效"
    assert router.resolve("新词新词").matched is True


def test_conflict_keeps_previous_table(store, tmp_path):
    """冲突时不覆盖原配置。"""
    _agent(store, "hermes-A", "小禾", ["小禾小禾"])
    kw = tmp_path / "kw.txt"
    router = WakeRouter(keywords_file=kw)
    assert router.apply().ok
    before = kw.read_text(encoding="utf-8")
    routes_before = router.routes

    # 制造冲突：给第二个身份同一个词
    _agent(store, "dsh-B", "小深", ["小禾小禾"])
    plan = router.apply()
    assert not plan.ok
    assert kw.read_text(encoding="utf-8") == before, "旧词表文件不能被改"
    assert router.routes == routes_before, "旧路由也不能被改"


def test_write_failure_keeps_previous(store, tmp_path, monkeypatch):
    """写文件失败时保留旧版本并提示。"""
    _agent(store, "hermes-A", "小禾", ["小禾小禾"])
    kw = tmp_path / "kw.txt"
    router = WakeRouter(keywords_file=kw)
    assert router.apply().ok
    routes_before = router.routes

    def boom(*a, **k):
        raise OSError("磁盘满了")

    monkeypatch.setattr("xmg_audio.core.wake_routing.apply_keywords_atomic", boom)
    plan = router.apply()
    assert not plan.ok
    assert "保留旧版本" in plan.error
    assert router.routes == routes_before


def test_generation_advances_on_success_only(store, tmp_path):
    _agent(store, "hermes-A", "小禾", ["小禾小禾"])
    router = WakeRouter(keywords_file=tmp_path / "kw.txt")
    g0 = router.generation
    router.apply()
    g1 = router.generation
    assert g1 > g0
    # 失败不推进
    _agent(store, "dsh-B", "小深", ["小禾小禾"])
    router.apply()
    assert router.generation == g1


def test_revoke_stops_routing(store):
    """撤销授权后旧词立刻失效。"""
    _agent(store, "hermes-A", "小禾", ["小禾小禾"])
    router = WakeRouter()
    assert router.resolve("小禾小禾").matched
    store.set_stage("hermes-A", "停用")
    assert router.resolve("小禾小禾").matched is False


# ---------------------------------------------------------------- 校验接口


def test_validate_flags_duplicates():
    out = validate_wake_words(["小禾小禾", "小禾小禾"])
    assert out["ok"] is False
    assert out["problems"]["duplicate"]


def test_validate_passes_distinct_words():
    assert validate_wake_words(["小禾小禾", "小深小深"])["ok"] is True


def test_validate_warns_short():
    out = validate_wake_words(["禾"])
    assert out["ok"] is True
    assert out["warnings"]


def test_cross_agent_conflict_detected(store):
    _agent(store, "hermes-A", "小禾", ["小禾小禾"])
    _agent(store, "dsh-B", "小深", ["小深小深"])
    router = WakeRouter()
    clash = router.conflicts_for({"agent_id": "dsh-B", "wake_words": ["小禾小禾"]})
    assert clash["ok"] is False
    assert clash["cross_agent"]


# ---------------------------------------------------------------- 声纹：禁止绕过


class _FakeVp:
    """可控的声纹替身。"""

    def __init__(self, *, enrolled=True, score=0.9, raise_on_verify=False):
        self.enrolled = enrolled
        self.threshold = 0.5
        self.path = "/tmp/vp.json"
        self.count = 3
        self._score = score
        self._raise = raise_on_verify

    def verify(self, samples):
        if self._raise:
            raise RuntimeError("模型炸了")
        return self._score >= self.threshold, self._score

    def enroll(self, samples):
        return [np.zeros(4) for _ in samples]

    def reset(self):
        self.enrolled = False


def test_disabled_speaker_allows():
    gate = SpeakerGate(_FakeVp(), enabled=False)
    out = gate.verify(np.zeros(16000, dtype=np.float32))
    assert out.ok is True


def test_enabled_not_enrolled_refuses():
    """启用但未录入必须拒绝——不能绕过。"""
    gate = SpeakerGate(_FakeVp(enrolled=False), enabled=True)
    out = gate.verify(np.zeros(16000, dtype=np.float32))
    assert out.ok is False
    assert "未录入" in out.reason


def test_enabled_model_missing_refuses():
    gate = SpeakerGate(None, enabled=True)
    out = gate.verify(np.zeros(16000, dtype=np.float32))
    assert out.ok is False
    assert "不可用" in out.reason or "不可用" in out.reason


def test_low_score_refuses():
    gate = SpeakerGate(_FakeVp(score=0.2), enabled=True)
    gate.set_threshold(0.5)
    out = gate.verify(np.zeros(16000, dtype=np.float32))
    assert out.ok is False
    assert out.score < out.threshold


def test_high_score_passes():
    gate = SpeakerGate(_FakeVp(score=0.9), enabled=True)
    gate.set_threshold(0.5)
    out = gate.verify(np.zeros(16000, dtype=np.float32))
    assert out.ok is True


def test_model_exception_refuses_not_passes():
    """校验器异常必须拒绝，不能因为「别把用户闷死」就放行。"""
    gate = SpeakerGate(_FakeVp(raise_on_verify=True), enabled=True)
    out = gate.verify(np.zeros(16000, dtype=np.float32))
    assert out.ok is False
    assert "已拒绝" in out.reason


def test_empty_audio_refuses():
    gate = SpeakerGate(_FakeVp(), enabled=True)
    out = gate.verify(np.zeros(0, dtype=np.float32))
    assert out.ok is False


def test_threshold_is_clamped():
    gate = SpeakerGate(_FakeVp(), enabled=True)
    assert gate.set_threshold(0.01) == MIN_THRESHOLD
    assert gate.set_threshold(0.999) == MAX_THRESHOLD


def test_threshold_affects_verdict():
    vp = _FakeVp(score=0.6)
    gate = SpeakerGate(vp, enabled=True)
    gate.set_threshold(0.5)
    assert gate.verify(np.zeros(10, dtype=np.float32)).ok is True
    gate.set_threshold(0.8)
    assert gate.verify(np.zeros(10, dtype=np.float32)).ok is False


def test_enroll_requires_three_samples():
    gate = SpeakerGate(_FakeVp(), enabled=True)
    assert gate.enroll([np.zeros(10)])["ok"] is False
    assert gate.enroll([np.zeros(10)] * 3)["ok"] is True


def test_enroll_without_model_fails():
    gate = SpeakerGate(None, enabled=True)
    assert gate.enroll([np.zeros(10)] * 3)["ok"] is False


def test_state_reports_missing_enrollment():
    gate = SpeakerGate(_FakeVp(enrolled=False), enabled=True)
    state = gate.state()
    assert state.enabled and not state.enrolled
    assert "没有录入" in state.reason or "未录入" in state.reason


def test_state_reports_disabled_reason():
    gate = SpeakerGate(_FakeVp(), enabled=False)
    assert "任何人都能唤醒" in gate.state().reason
