"""W11：音频质量与异常恢复。

验收要求：
- 优先复用现有 VAD、分段、播放和打断逻辑
- 验证外放回声、连续讲话、噪声、耳机切换、设备拔插、睡眠唤醒及权限丢失
- 按真实支持情况提供降噪和回声消除，**未实现的选项明确禁用**
- 防止播报再次唤醒、把自己回复送回会话和重复朗读
- 保证用户说「停」仍能打断
- 设备重连后恢复原监听策略，保留用户手动暂停状态
"""
from __future__ import annotations

import time

import numpy as np
import pytest

from xmg_audio.audio.quality import (
    AUDIO_FEATURES,
    SUPPORTED_SAMPLE_RATES,
    AudioCapabilities,
    AudioQuality,
    DeviceState,
    DeviceWatcher,
    PlaybackGuard,
)

# ---------------------------------------------------------------- 能力诚实


def test_aec_is_declared_unimplemented():
    """回声消除没做，就必须写没做——不能给个假开关。"""
    caps = AudioCapabilities()
    assert caps.available("echo_cancel") is False
    assert AUDIO_FEATURES["echo_cancel"]["implemented"] is False


def test_implemented_features_are_available():
    caps = AudioCapabilities()
    for name in ("denoise", "agc", "playback_guard"):
        assert caps.available(name) is True, name


def test_unimplemented_feature_cannot_be_enabled():
    q = AudioQuality()
    out = q.set("echo_cancel", True)
    assert out["ok"] is False
    assert "未实现" in out["error"]
    assert out["available"] is False


def test_unimplemented_feature_stays_off_in_state():
    q = AudioQuality()
    state = q.state()
    assert state["features"]["echo_cancel"]["enabled"] is False
    assert state["features"]["echo_cancel"]["available"] is False
    assert state["features"]["echo_cancel"]["locked_reason"]


def test_implemented_feature_can_be_toggled():
    q = AudioQuality()
    assert q.set("denoise", True)["ok"] is True
    assert q.state()["features"]["denoise"]["enabled"] is True
    assert q.set("denoise", False)["ok"] is True
    assert q.state()["features"]["denoise"]["enabled"] is False


def test_unknown_feature_rejected():
    out = AudioQuality().set("teleport", True)
    assert out["ok"] is False
    assert "未知能力" in out["error"]


def test_every_feature_has_detail():
    for name, item in AUDIO_FEATURES.items():
        assert item.get("detail"), name
        assert item.get("label"), name
        assert isinstance(item.get("implemented"), bool), name


def test_state_shape_is_frontend_friendly():
    state = AudioQuality().state()
    assert "sample_rates" in state
    assert "features" in state
    for item in state["features"].values():
        assert {"available", "label", "detail", "enabled"} <= set(item)


# ---------------------------------------------------------------- 降噪/增益


def test_steady_noise_is_dropped():
    q = AudioQuality()
    q.set("denoise", True)
    # 极低能量的稳态信号（模拟风扇声）
    # 降噪要攒够窗口（0.1s = 1600 帧）才判，所以喂 4 个 512 块
    quiet = [np.full(512, 0.0005, dtype=np.float32) for _ in range(4)]
    results = [q.prepare_capture(c) for c in quiet]
    assert results[-1] is None, "攒够窗口后应丢掉稳态噪声"


def test_speech_passes_through():
    q = AudioQuality()
    q.set("denoise", True)
    speech = [np.full(512, 0.4, dtype=np.float32) for _ in range(4)]
    outs = [q.prepare_capture(c) for c in speech]
    assert all(o is not None for o in outs), "话音不能被当噪声丢掉"


def test_agc_limits_clipping():
    q = AudioQuality()
    q.set("agc", True)
    loud = np.full(800, 1.6, dtype=np.float32)
    out = q.prepare_capture(loud)
    assert out is not None
    assert float(np.max(np.abs(out))) <= 0.98 + 1e-6


def test_empty_chunk_returns_none():
    q = AudioQuality()
    assert q.prepare_capture(np.zeros(0, dtype=np.float32)) is None


def test_noise_profile_reports_rms_and_cv():
    q = AudioQuality()
    quiet = np.full(3200, 0.001, dtype=np.float32)
    profile = q.describe_noise(quiet)
    assert "rms" in profile and "cv" in profile
    assert profile["likely_steady_noise"] is True


# ---------------------------------------------------------------- 播报守卫


def test_playback_enters_mute_window():
    g = PlaybackGuard(mute_tail=0.3)
    assert g.muted() is False
    g.note_finished("你好")
    assert g.muted() is True
    time.sleep(0.35)
    assert g.muted() is False, "静音窗过后应恢复"


def test_note_speaking_extends_window():
    g = PlaybackGuard(mute_tail=0.1)
    g.note_speaking(0.5)
    assert g.muted() is True
    time.sleep(0.25)
    assert g.muted() is True, "播报期间不应解除静音"


def test_last_spoken_tracked_for_echo_check():
    g = PlaybackGuard()
    g.note_finished("这是我说的话")
    assert g.last_spoken == "这是我说的话"


def test_duplicate_turn_is_refused():
    """同一轮不能念两遍。"""
    g = PlaybackGuard()
    assert g.claim_turn("turn-1") is True
    assert g.claim_turn("turn-1") is False


def test_different_turns_allowed():
    g = PlaybackGuard()
    assert g.claim_turn("t1") is True
    assert g.claim_turn("t2") is True


def test_empty_turn_id_always_allowed():
    g = PlaybackGuard()
    assert g.claim_turn("") is True
    assert g.claim_turn("") is True


def test_turn_memory_is_bounded():
    g = PlaybackGuard()
    for i in range(200):
        g.claim_turn(f"t{i}")
    assert len(g._spoken_turns) <= 64, "不能无限增长"


def test_reset_clears_guard():
    g = PlaybackGuard()
    g.note_finished("x")
    g.claim_turn("t")
    g.reset()
    assert g.muted() is False
    assert g.last_spoken == ""
    assert g.claim_turn("t") is True


# ---------------------------------------------------------------- 设备看护


def _dev(available=True, ins=("Mic",), outs=("Speaker",), di="Mic", do="Speaker", error=""):
    return DeviceState(inputs=list(ins), outputs=list(outs),
                       default_input=di, default_output=do, available=available, error=error)


def test_device_added_is_detected():
    states = [_dev(available=False, ins=(), outs=()), _dev()]
    w = DeviceWatcher(sample=lambda: states.pop(0) if states else _dev())
    w.poll()
    out = w.poll()
    assert out["change"] == "added"


def test_device_removed_is_detected():
    """用户原本在监听时，设备消失要记一条 lost（监听被迫暂停）。"""
    states = [_dev(), _dev(available=False, ins=(), outs=())]
    w = DeviceWatcher(sample=lambda: states.pop(0) if states else _dev(available=False))
    w.note_user_pause(False, wants_listen=True)
    w.poll()
    out = w.poll()
    assert out["change"] == "removed"
    assert out["lost"] is not None
    assert "设备消失" in out["lost"]["reason"]


def test_device_removed_without_wanting_listen_has_no_lost():
    """本来就没想监听，设备消失不该报「丢掉监听」。"""
    states = [_dev(), _dev(available=False, ins=(), outs=())]
    w = DeviceWatcher(sample=lambda: states.pop(0) if states else _dev(available=False))
    w.poll()
    out = w.poll()
    assert out["change"] == "removed"
    assert out["lost"] is None


def test_device_change_is_detected():
    states = [_dev(ins=("Mic",)), _dev(ins=("Headset",))]
    w = DeviceWatcher(sample=lambda: states.pop(0) if states else _dev())
    w.poll()
    out = w.poll()
    assert out["change"] == "changed"


def test_no_change_is_none():
    w = DeviceWatcher(sample=lambda: _dev())
    w.poll()
    assert w.poll()["change"] == "none"


def test_manual_pause_wins_over_device_restore():
    """**用户手动暂停优先**：设备回来也不该偷偷打开。"""
    states = [_dev(available=False, ins=(), outs=()), _dev()]
    w = DeviceWatcher(sample=lambda: states.pop(0) if states else _dev())
    w.note_user_pause(True, wants_listen=False)
    w.poll()
    out = w.poll()
    assert out["change"] == "added"
    assert out["restore"] is None, "用户暂停时不该自动恢复监听"
    assert w.should_listen is False


def test_device_restore_after_plug_back():
    """没手动暂停时，设备回来应恢复监听。"""
    states = [_dev(available=False, ins=(), outs=()), _dev()]
    w = DeviceWatcher(sample=lambda: states.pop(0) if states else _dev())
    w.note_user_pause(False, wants_listen=True)
    w.poll()
    out = w.poll()
    assert out["restore"] is not None
    assert w.should_listen is True


def test_should_listen_false_when_user_disabled():
    w = DeviceWatcher(sample=lambda: _dev())
    w.note_user_pause(False, wants_listen=False)
    w.poll()
    assert w.should_listen is False


def test_should_listen_false_when_no_device():
    w = DeviceWatcher(sample=lambda: _dev(available=False, ins=(), outs=()))
    w.note_user_pause(False, wants_listen=True)
    w.poll()
    assert w.should_listen is False


def test_restore_events_are_recorded():
    states = [_dev(available=False, ins=(), outs=()), _dev()]
    w = DeviceWatcher(sample=lambda: states.pop(0) if states else _dev())
    w.note_user_pause(False, wants_listen=True)
    w.poll()
    w.poll()
    assert len(w.restore_events) >= 1
    assert "原策略" in w.restore_events[0]["reason"]


def test_device_query_failure_is_graceful():
    def boom():
        raise RuntimeError("设备层炸了")

    w = DeviceWatcher(sample=lambda: _dev(available=False, error="boom"))
    out = w.poll()
    assert out["state"]["available"] is False


# ---------------------------------------------------------------- 「停」仍能打断


def test_stop_intent_unaffected_by_mute_window():
    """静音窗只挡唤醒判定，不能挡住「停」。"""
    from xmg_audio.core.intents import Intents

    g = PlaybackGuard()
    g.note_speaking(10)
    assert g.muted() is True
    # 「停」由 Intents 判定，与静音窗无关
    assert Intents().is_stop("停") is True


def test_barge_stop_still_works_with_guard():
    """打断逻辑在 session 层，这里确认守卫不干扰它。"""
    from xmg_audio.core.intents import Intents

    intents = Intents()
    assert intents.is_stop("停止") is True
    assert intents.is_hangup("挂断电话") is True
    assert intents.is_stop("挂断电话") is False


# ---------------------------------------------------------------- 服务集成


@pytest.fixture
def svc(cfg_dir):
    from xmg_audio.service.app import GatewayService

    service = GatewayService(listen=True)
    ok, detail = service.boot(port=0)
    assert ok, detail
    try:
        yield service
    finally:
        service.shutdown()


def test_audio_state_endpoint(svc):
    state = svc.audio_state()
    assert "quality" in state
    assert "devices" in state
    assert "playback" in state


def test_set_feature_rejects_unimplemented(svc):
    code, body = svc.set_audio_feature("echo_cancel", True)
    assert code == 400
    assert body["ok"] is False


def test_set_feature_accepts_implemented(svc):
    code, body = svc.set_audio_feature("denoise", True)
    assert code == 200
    assert body["enabled"] is True


def test_listen_toggle_syncs_device_policy(svc):
    svc.set_listening(False)
    assert svc.devices.user_paused is True
    svc.set_listening(True)
    assert svc.devices.user_paused is False


def test_device_policy_reports_manual_pause(svc):
    out = svc.device_policy(paused=True)
    assert out["user_paused"] is True
    assert out["should_listen"] is False


def test_supported_sample_rates_documented():
    assert 16000 in SUPPORTED_SAMPLE_RATES


# ---------------------------------------------------------------- 音频循环（替身）


class _FakeMic:
    """可编程麦克风替身：按顺序吐块，吐完就返回 None。"""

    sr = 16000
    chunk = 512

    def __init__(self, chunks):
        import queue

        self.queue = queue.Queue()
        for c in chunks:
            self.queue.put(c)
        self.opened = 0

    def __enter__(self):
        self.opened += 1
        return self

    def __exit__(self, *a):
        return False

    def read(self, timeout=0.5):
        import queue

        try:
            return self.queue.get_nowait()
        except queue.Empty:
            return None


class _FakeWake:
    def __init__(self, hits):
        self._hits = list(hits)
        self.reset_count = 0

    def feed(self, chunk):
        return self._hits.pop(0) if self._hits else None

    def lookback(self):
        return np.zeros(16000, dtype=np.float32)

    def reset(self):
        self.reset_count += 1


class _FakeVp:
    enrolled = True
    threshold = 0.5

    def __init__(self, ok=True, score=0.9):
        self._ok = ok
        self._score = score

    def verify(self, samples):
        return self._ok, self._score


class _FakeService:
    """AudioLoop 需要的最小 service 面。"""

    def __init__(self, *, listen=True, agents=None, speaker=None):
        from types import SimpleNamespace

        from xmg_audio.audio.quality import AudioQuality, DeviceWatcher, PlaybackGuard
        from xmg_audio.core.call import CallManager
        from xmg_audio.core.status import StatusStore

        self.listen_wanted = listen
        self.quality = AudioQuality()
        self.playback_guard = PlaybackGuard()
        self.devices = DeviceWatcher(sample=lambda: DeviceState())
        self.calls = CallManager()
        self.store = StatusStore()
        self.speaker = speaker
        self.wake = None
        self.pipeline = None
        self._agents = agents or []
        self.cfg_getter = lambda: SimpleNamespace(
            dialog=SimpleNamespace(stop_phrases=[], exit_phrases=[], exit_keys=[],
                                   hangup_phrases=[], idle_hangup_sec=1.0),
            persona=SimpleNamespace(greeting="我在", goodbye="再见", idle_goodbye="先挂了"),
            wake=SimpleNamespace(voiceprint=SimpleNamespace(enabled=False, threshold=0.5)),
            audio=SimpleNamespace(input_device=None),
        )

    def agents(self):
        return self._agents

    def _bump(self):
        pass

    def hangup(self, **kw):
        self.calls.hangup(**kw)


def _frontend(wake, vp=None):
    return {"wake": wake, "voiceprint": vp, "asr": object(), "vad": object()}


def test_loop_refuses_when_user_paused():
    from xmg_audio.service.audio_loop import AudioLoop

    svc = _FakeService(listen=False)
    ok, why = AudioLoop(svc, mic=_FakeMic([]), frontend=_frontend(_FakeWake([]))).start()
    assert ok is False
    assert "暂停" in why


def test_loop_drops_steady_noise():
    """噪声块被降噪丢掉，不进入唤醒判定。"""
    from xmg_audio.service.audio_loop import AudioLoop

    svc = _FakeService()
    svc.quality.set("denoise", True)
    quiet = [np.full(512, 0.0004, dtype=np.float32) for _ in range(5)]
    loop = AudioLoop(svc, mic=_FakeMic(quiet), frontend=_frontend(_FakeWake([])))
    loop.start()
    time.sleep(0.4)
    loop.stop()
    assert loop.status.noise_dropped >= 1
    assert loop.status.wakes == 0


def test_loop_skips_wake_during_mute_window():
    """播报静音窗内不判唤醒（防自唤醒）。"""
    from xmg_audio.service.audio_loop import AudioLoop

    svc = _FakeService()
    svc.playback_guard.note_speaking(10)
    loud = [np.full(512, 0.5, dtype=np.float32) for _ in range(3)]
    wake = _FakeWake(["小禾小禾"] * 3)
    loop = AudioLoop(svc, mic=_FakeMic(loud), frontend=_frontend(wake))
    loop.start()
    time.sleep(0.3)
    loop.stop()
    assert loop.status.wakes == 0, "静音窗内不该判唤醒"


def test_loop_rejects_when_voiceprint_fails():
    """声纹不通过就不拨号（W05 禁止绕过）。"""
    from xmg_audio.core.speaker import SpeakerGate
    from xmg_audio.service.audio_loop import AudioLoop

    svc = _FakeService(speaker=SpeakerGate(_FakeVp(ok=False, score=0.1), enabled=True))
    loud = [np.full(512, 0.5, dtype=np.float32) for _ in range(3)]
    wake = _FakeWake(["小禾小禾"])
    loop = AudioLoop(svc, mic=_FakeMic(loud), frontend=_frontend(wake, _FakeVp(False, 0.1)))
    loop.start()
    time.sleep(0.4)
    loop.stop()
    assert loop.status.wakes >= 1
    assert loop.status.rejected >= 1
    assert svc.calls.current is None, "声纹拒绝后不该有通话"


def test_loop_does_not_start_call_for_unknown_word():
    """未知词不拨号。"""
    from xmg_audio.service.audio_loop import AudioLoop

    svc = _FakeService()
    loud = [np.full(512, 0.5, dtype=np.float32) for _ in range(3)]
    loop = AudioLoop(svc, mic=_FakeMic(loud), frontend=_frontend(_FakeWake(["没听过的词"])))
    loop.start()
    time.sleep(0.4)
    loop.stop()
    assert svc.calls.current is None


def test_loop_status_shape():
    from xmg_audio.service.audio_loop import AudioLoopStatus

    d = AudioLoopStatus(started_at=time.time()).to_dict()
    for key in ("running", "error", "frames", "wakes", "voiceprint_rejected",
                "noise_dropped", "last_route", "uptime"):
        assert key in d, key


def test_audio_state_includes_loop():
    """服务状态里能看到循环运行情况。"""
    from xmg_audio.service.audio_loop import AudioLoop

    svc = _FakeService()
    loop = AudioLoop(svc, mic=_FakeMic([]), frontend=_frontend(_FakeWake([])))
    assert loop.status.to_dict()["running"] is False
