"""W06：全局只接通一个 Agent。

验收要求：
- A 通话时呼叫 B，只有 A 持有通话
- 挂断 A 后接通 B，再回 A
- 让 A 的旧回复在 B 通话时到达，B 不显示也不播报
- 无关会话 C 零新增
- 快速双击、同时唤醒、打断、断线和窗口事件
"""
from __future__ import annotations

import queue

import numpy as np
import pytest

from xmg_audio import config as cfg_mod
from xmg_audio.core.call import (
    HANGUP_REASONS,
    CallManager,
    clean_speech_text,
)
from xmg_audio.core.identity import CALLABLE, IdentityStore


@pytest.fixture
def store(cfg_dir):
    cfg_mod.save_partial("agent.identities", [])
    cfg_mod.save_partial("agent.channels", [])
    cfg_mod.reload()
    return IdentityStore()


def _agent(store, agent_id, name, *, session="s-A", platform="hermes", stage=CALLABLE):
    store.upsert_channel({
        "platform": platform, "project": f"/proj-{agent_id}", "session_ref": session,
    })
    ch = store.channels()[-1]["channel_id"]
    store.upsert_identity({
        "agent_id": agent_id, "name": name, "platform": platform,
        "channel_id": ch, "wake_words": [f"{name}{name}"], "source": "user",
    })
    # upsert 新身份默认是「待授权」，必须显式设置阶段
    store.set_stage(agent_id, stage)
    return store.by_id(agent_id)


@pytest.fixture
def calls():
    return CallManager()


# ---------------------------------------------------------------- 唯一准入


def test_one_call_at_a_time(store, calls):
    _agent(store, "A", "小禾")
    _agent(store, "B", "小深")
    assert calls.begin("A").ok is True
    second = calls.begin("B")
    assert second.ok is False
    assert second.code == 409
    assert "通话中" in second.reason
    assert second.payload["in_call"] is True


def test_refusal_says_no_queue_and_no_transfer(store, calls):
    _agent(store, "A", "小禾")
    _agent(store, "B", "小深")
    calls.begin("A")
    out = calls.begin("B")
    assert "不会排队" in out.payload["note"]
    assert "不会自动转接" in out.payload["note"]


def test_double_click_refused(store, calls):
    _agent(store, "A", "小禾")
    assert calls.begin("A").ok
    assert calls.begin("A").ok is False


def test_dial_webui_and_voice_share_gate(store, calls):
    """语音与 WebUI 共用同一准入。"""
    _agent(store, "A", "小禾")
    assert calls.begin("A", source="voice").ok
    assert calls.begin("A", source="webui").ok is False


def test_unknown_agent_refused(store, calls):
    out = calls.begin("nope")
    assert out.ok is False and out.code == 404


def test_non_callable_refused_with_next_step(store, calls):
    _agent(store, "A", "小禾", stage="验证中")
    out = calls.begin("A")
    assert out.ok is False
    assert out.payload["stage"] == "验证中"
    assert out.next_step, "要告诉用户下一步"


def test_unbound_channel_refused(store, calls):
    """没有会话标识就不能拨——禁止就近发。"""
    store.upsert_identity({"agent_id": "X", "name": "无会话", "source": "user"})
    store.set_stage("X", CALLABLE)
    out = calls.begin("X")
    assert out.ok is False
    assert "还没有绑定原生会话" in out.reason


def test_call_carries_channel_and_session(store, calls):
    _agent(store, "A", "小禾", session="sess-A")
    out = calls.begin("A")
    call = out.payload["call"]
    assert call["session_ref"] == "sess-A"
    assert call["channel_id"]
    assert call["agent_id"] == "A"


# ---------------------------------------------------------------- 回复归属


def test_reply_accepted(store, calls):
    _agent(store, "A", "小禾")
    call = calls.begin("A").payload["call"]
    turn = calls.next_turn(call["call_id"])
    out = calls.accept_reply(agent_id="A", call_id=call["call_id"], turn_id=turn, text="回复")
    assert out.ok is True
    assert out.payload["accepted"] is True


def test_wrong_agent_rejected(store, calls):
    _agent(store, "A", "小禾")
    _agent(store, "B", "小深")
    call = calls.begin("A").payload["call"]
    turn = calls.next_turn(call["call_id"])
    out = calls.accept_reply(agent_id="B", call_id=call["call_id"], turn_id=turn, text="插话")
    assert out.ok is False
    assert out.payload["reason"] == "wrong_agent"


def test_stale_call_rejected(store, calls):
    """A 挂断后接通 B，A 的旧回复到达时 B 不受影响。"""
    _agent(store, "A", "小禾")
    _agent(store, "B", "小深")
    call_a = calls.begin("A").payload["call"]
    turn_a = calls.next_turn(call_a["call_id"])
    calls.hangup(reason="user", call_id=call_a["call_id"])
    call_b = calls.begin("B").payload["call"]
    calls.next_turn(call_b["call_id"])

    late = calls.accept_reply(agent_id="A", call_id=call_a["call_id"], turn_id=turn_a,
                              text="A 的迟到回复")
    assert late.ok is False, "A 的旧回复不能在 B 通话时被接受"
    # 归属校验先命中 wrong_agent/closed，两者都是正确拒绝
    assert late.payload["reason"] in ("call_closed", "stale_call", "wrong_agent")
    assert calls.current.call_id == call_b["call_id"], "B 的通话不受影响"


def test_duplicate_turn_rejected(store, calls):
    _agent(store, "A", "小禾")
    call = calls.begin("A").payload["call"]
    turn = calls.next_turn(call["call_id"])
    assert calls.accept_reply(agent_id="A", call_id=call["call_id"], turn_id=turn, text="一").ok
    again = calls.accept_reply(agent_id="A", call_id=call["call_id"], turn_id=turn, text="重复")
    assert again.ok is False
    assert again.payload["reason"] == "duplicate_turn"


def test_no_call_rejected(store, calls):
    assert calls.accept_reply(agent_id="A", call_id="x", turn_id="0", text="无").ok is False


# ---------------------------------------------------------------- 挂断


def test_hangup_clears_call(store, calls):
    _agent(store, "A", "小禾")
    assert calls.begin("A").payload["call"]
    out = calls.hangup(reason="user")
    assert out.ok and out.payload["hangup"] is True
    assert out.payload["label"] == HANGUP_REASONS["user"]
    assert calls.current is None


def test_hangup_twice_is_harmless(store, calls):
    _agent(store, "A", "小禾")
    calls.begin("A")
    calls.hangup()
    second = calls.hangup()
    assert second.ok is True
    assert second.payload["hangup"] is False


def test_stale_hangup_does_not_close_new_call(store, calls):
    """旧窗口迟到的关闭信号不能挂断新通话。"""
    _agent(store, "A", "小禾")
    call_a = calls.begin("A").payload["call"]
    calls.hangup(call_id=call_a["call_id"])
    call_b = calls.begin("A").payload["call"]

    stale = calls.hangup(reason="window_closed", call_id=call_a["call_id"])
    assert stale.ok is False
    assert stale.payload["reason"] == "stale_hangup"
    assert calls.current is not None, "新通话必须还活着"
    assert calls.current.call_id == call_b["call_id"]


def test_hangup_drains_audio_queue(store):
    """挂断要清空缓存音频。"""
    q: queue.Queue[np.ndarray] = queue.Queue()
    for _ in range(5):
        q.put(np.zeros(160, dtype=np.float32))
    calls = CallManager(audio_queue=q)
    _agent(store, "A", "小禾")
    calls.begin("A")
    out = calls.hangup()
    assert out.payload["drained_audio"] == 5
    assert q.empty()


def test_hangup_keeps_background_task(store, calls):
    """挂断**不取消**宿主任务，只记录它还在跑。"""
    _agent(store, "A", "小禾")
    call = calls.begin("A").payload["call"]
    turn = calls.next_turn(call["call_id"])
    calls.accept_reply(agent_id="A", call_id=call["call_id"], turn_id=turn,
                       text="长任务结果", done=True)
    out = calls.hangup()
    assert out.payload["task_running"] is True
    assert "后台任务继续" in out.payload["note"]
    assert calls.last_hangup["task_running"] is True


def test_all_hangup_reasons_have_labels():
    for key, label in HANGUP_REASONS.items():
        assert label, f"{key} 缺文案"
    assert set(HANGUP_REASONS) >= {"user", "voice", "webui", "timeout", "binding_lost", "window_closed"}


# ---------------------------------------------------------------- A → B → A


def test_a_then_b_then_a_back(store, calls):
    """挂断 A 后接通 B，再回 A。"""
    _agent(store, "A", "小禾", session="s-A")
    _agent(store, "B", "小深", session="s-B")

    a1 = calls.begin("A").payload["call"]
    assert a1["session_ref"] == "s-A"
    calls.hangup()

    b1 = calls.begin("B").payload["call"]
    assert b1["session_ref"] == "s-B"
    calls.hangup()

    a2 = calls.begin("A").payload["call"]
    assert a2["session_ref"] == "s-A", "回到 A 必须用原来的会话"
    assert a2["call_id"] != a1["call_id"], "每次通话新 call_id"


def test_new_call_gets_fresh_turn_sequence(store, calls):
    _agent(store, "A", "小禾")
    a1 = calls.begin("A").payload["call"]
    t1 = calls.next_turn(a1["call_id"])
    calls.hangup()
    a2 = calls.begin("A").payload["call"]
    t2 = calls.next_turn(a2["call_id"])
    assert t1 != t2
    assert t2.startswith(a2["call_id"])


# ---------------------------------------------------------------- 口播清洗


def test_speech_uses_agent_text_when_given(store, calls):
    _agent(store, "A", "小禾")
    call = calls.begin("A").payload["call"]
    turn = calls.next_turn(call["call_id"])
    out = calls.accept_reply(agent_id="A", call_id=call["call_id"], turn_id=turn,
                             text="完整回复 **带 markdown**", speech_text="干净口语")
    assert out.payload["speech"] == "干净口语"
    assert out.payload["speech_source"] == "agent"


def test_speech_cleaned_when_absent(store, calls):
    _agent(store, "A", "小禾")
    call = calls.begin("A").payload["call"]
    turn = calls.next_turn(call["call_id"])
    out = calls.accept_reply(agent_id="A", call_id=call["call_id"], turn_id=turn,
                             text="看这个 [链接](https://x.com) 和 `code`")
    assert out.payload["speech_source"] == "cleaned"
    assert "https" not in out.payload["speech"]
    assert "`" not in out.payload["speech"]


def test_clean_removes_code_blocks():
    out = clean_speech_text("说明：\n```python\nprint(1)\n```\n结束")
    assert "print(1)" not in out
    assert "代码略" in out


def test_clean_removes_markdown_emphasis():
    assert clean_speech_text("这是**重点**") == "这是重点"


def test_clean_truncates_at_sentence():
    long_text = "第一句话。" + "很长的内容" * 200
    out = clean_speech_text(long_text)
    assert len(out) <= 241
    assert out.endswith(("。", "…"))


def test_clean_handles_empty():
    assert clean_speech_text("") == ""


# ---------------------------------------------------------------- 事件隔离


def test_closed_call_events_are_recognised(store, calls):
    _agent(store, "A", "小禾")
    call = calls.begin("A").payload["call"]
    calls.hangup()
    assert calls.is_closed_event(call["call_id"]) is True
    assert calls.is_closed_event("never-existed") is False


def test_wake_generation_recorded(store, calls):
    _agent(store, "A", "小禾")
    call = calls.begin("A").payload["call"]
    calls.note_wake_generation(call["call_id"], 7)
    assert calls.current.wake_generation == 7


def test_rebind_deferred_during_call(store, calls):
    """通话中改词表应延后到挂断后应用。"""
    _agent(store, "A", "小禾")
    assert calls.rebind_after_hangup() is False
    calls.begin("A")
    assert calls.rebind_after_hangup() is True
    calls.hangup()
    assert calls.rebind_after_hangup() is False
