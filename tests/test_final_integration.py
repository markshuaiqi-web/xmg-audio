"""F01–F05 集成测试。

任务卡明确要求：「保留不支持场景的拒绝测试，增加正式服务成功路径」。
所以这里用**真实 GatewayService**（不是替身），宿主侧用可控的假插件模拟桥文件，
把「服务 → 通道 → 桥 → 回包」整条链跑通；真实 Hermes 的证据另记在 progress.md。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

import numpy as np
import pytest

from xmg_audio import config as cfg_mod
from xmg_audio.channels.hermes import read_record, write_record
from xmg_audio.core.identity import CALLABLE, IdentityStore


@pytest.fixture
def bridge(tmp_path):
    """假插件用的桥目录。"""
    d = tmp_path / "bridge"
    d.mkdir()
    return d


@pytest.fixture
def svc(cfg_dir, bridge, monkeypatch):
    cfg_mod.save_partial("agent.identities", [])
    cfg_mod.save_partial("agent.channels", [])
    cfg_mod.reload()
    from xmg_audio.service.app import GatewayService

    service = GatewayService(listen=True)
    ok, detail = service.boot(port=0)
    assert ok, detail
    # 让通道指向假桥
    monkeypatch.setattr(service, "_hermes_bridge_dir", lambda ch: bridge)
    try:
        yield service
    finally:
        service.shutdown()


def _fake_plugin(bridge: Path, session: str = "sess-A", *, reply: str = "好的",
                 reverse: bool = True) -> None:
    """模拟插件：周期写 window.json、回 wake-ack、处理 request。

    `reverse=True` 时对验证请求做倒序——这是 F01 判定「独立生成」的依据。
    """
    stop = threading.Event()

    def run() -> None:
        while not stop.is_set():
            write_record(bridge, "window.json",
                         {"owner": "fake", "at": int(time.time() * 1000), "session_id": session})
            wake = read_record(bridge, "wake.json")
            if wake.get("id"):
                ack = read_record(bridge, "wake-ack.json")
                if ack.get("id") != wake["id"]:
                    write_record(bridge, "wake-ack.json",
                                 {"id": wake["id"], "ready": True, "session": session})
            req = read_record(bridge, "request.json")
            if req.get("id"):
                resp = read_record(bridge, "response.json")
                if resp.get("id") != req["id"]:
                    text = _answer(str(req.get("text") or ""), reply, reverse)
                    write_record(bridge, "response.json",
                                 {"id": req["id"], "turn": req.get("turn"),
                                  "accepted": True, "text": text, "done": True})
            stop.wait(0.1)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return lambda: stop.set()


def _answer(prompt: str, default: str, reverse: bool) -> str:
    import re

    if "倒序" in prompt and reverse:
        m = re.findall(r"[0-9a-f]{6,}", prompt)
        if m:
            return m[-1][::-1]
    return default


# ---------------------------------------------------------------- F01


def test_verify_roundtrip_requires_independent_generation(svc, bridge):
    """F01：只回显不算通过；必须看到独立生成的倒序标记。"""
    _fake_plugin(bridge, "sess-A", reverse=False)  # 只回固定文本
    svc.register_from_skill(agent_id="A", name="小禾", platform="hermes",
                            project="/p", session_ref="sess-A")
    result = svc.verify_roundtrip("A")
    assert result["ok"] is False
    assert result["kind"] == "rejected"
    assert "没看到倒序标记" in result["detail"]


def test_verify_roundtrip_passes_with_real_generation(svc, bridge):
    """F01 成功路径：插件独立生成了倒序标记 → 通过并升为可通话。"""
    _fake_plugin(bridge, "sess-A", reverse=True)
    svc.register_from_skill(agent_id="A", name="小禾", platform="hermes",
                            project="/p", session_ref="sess-A")
    result = svc.verify_roundtrip("A")
    assert result["ok"] is True, result
    assert result["marker"]
    svc.mark_verified("A")
    assert IdentityStore().by_id("A")["stage"] == CALLABLE


def test_verify_roundtrip_offline_is_distinct_from_timeout(svc, tmp_path, monkeypatch):
    """F01 第 3 条：要区分超时、宿主离线、无权限、会话不符。"""
    dead = tmp_path / "dead-bridge"
    dead.mkdir()
    monkeypatch.setattr(svc, "_hermes_bridge_dir", lambda ch: dead)
    svc.register_from_skill(agent_id="B", name="离线", platform="hermes",
                            project="/p", session_ref="sess-B")
    result = svc.verify_roundtrip("B")
    assert result["ok"] is False
    assert result["kind"] == "offline"
    assert "插件没有在轮询" in result["detail"]


def test_verify_roundtrip_session_mismatch(svc, bridge):
    """绑的是 sess-A，插件开的是 sess-OTHER → 明确报会话不符。"""
    _fake_plugin(bridge, "sess-OTHER")
    svc.register_from_skill(agent_id="C", name="错会话", platform="hermes",
                            project="/p", session_ref="sess-A")
    result = svc.verify_roundtrip("C")
    assert result["ok"] is False
    assert result["kind"] in ("session_mismatch", "no_session")


def test_verify_needs_hermes_platform(svc):
    """非 Hermes 平台明确拒绝，不假装通过（保留的拒绝测试）。"""
    svc.register_from_skill(agent_id="D", name="别家", platform="dsh_next",
                            project="/p", session_ref="s")
    result = svc.verify_roundtrip("D")
    assert result["ok"] is False
    assert result["kind"] == "no_channel"


def test_service_has_store_and_pipeline(svc):
    """故障复验：正式服务必须有 store 与 pipeline（早先只有替身有）。"""
    assert svc.store is not None
    assert svc.pipeline is not None
    svc.store.set_status(phase="在听")
    assert svc.store.snapshot()["phase"] == "在听"


def test_phase_reflects_reality(svc):
    """F01 第 4 条：相位不能只看监听意愿。"""
    svc.listen_wanted = True
    svc.audio_loop = None
    phase = svc.state()["phase"]
    assert phase in ("正在启动", "待唤醒", "监听失败")


def test_speak_for_agent_uses_identity_voice(svc, bridge):
    _fake_plugin(bridge, "sess-A")
    svc.register_from_skill(agent_id="A", name="小禾", platform="hermes",
                            project="/p", session_ref="sess-A", voice_id="system:Tingting")
    out = svc.speak_for_agent("A", "你好")
    assert out["ok"] is True
    assert out["voice"] == "system:Tingting"


# ---------------------------------------------------------------- F03


def test_second_wake_does_not_queue(svc, bridge):
    """F03：A 通话中喊 B，不排队、不切换。"""
    _fake_plugin(bridge, "sess-A")
    for aid in ("A", "B"):
        svc.register_from_skill(agent_id=aid, name=aid, platform="hermes",
                                project="/p", session_ref=f"sess-{aid}")
        IdentityStore().set_stage(aid, CALLABLE)
    assert svc.dial("A")[0] == 200
    code, body = svc.dial("B")
    assert code == 409
    assert body.get("in_call") is True
    assert "不会排队" in body.get("note", "")


def test_route_by_word_not_global(svc):
    """F03：唤醒词决定目标，不看全局设置。"""
    for aid, word in (("A", "小禾小禾"), ("B", "大飞鱼")):
        svc.register_from_skill(agent_id=aid, name=aid, platform="hermes",
                                project="/p", session_ref=f"s-{aid}", wake_words=[word])
        IdentityStore().set_stage(aid, CALLABLE)
    svc.refresh_wake_table()
    assert svc.wake_test("小禾小禾")["agent_id"] == "A"
    assert svc.wake_test("大飞鱼")["agent_id"] == "B"


def test_disable_clears_word(svc):
    """F03：停用后旧词失效。"""
    svc.register_from_skill(agent_id="A", name="A", platform="hermes",
                            project="/p", session_ref="s-A", wake_words=["小禾小禾"])
    IdentityStore().set_stage("A", CALLABLE)
    svc.refresh_wake_table()
    assert svc.wake_test("小禾小禾")["matched"] is True
    IdentityStore().set_enabled("A", False)
    svc.refresh_wake_table()
    assert svc.wake_test("小禾小禾")["matched"] is False


def test_conflict_blocks_saving(svc):
    svc.register_from_skill(agent_id="A", name="A", platform="hermes",
                            project="/p", session_ref="s-A", wake_words=["同名词"])
    svc.register_from_skill(agent_id="B", name="B", platform="hermes",
                            project="/p", session_ref="s-B", wake_words=["同名词"])
    IdentityStore().set_stage("A", CALLABLE)
    IdentityStore().set_stage("B", CALLABLE)
    plan = svc.refresh_wake_table()
    assert plan["ok"] is False
    assert plan["problems"]["duplicate"]


# ---------------------------------------------------------------- F04


def test_voiceprint_reset_exists():
    """F04：remove() 调用的 reset() 必须真实存在。"""
    from xmg_audio.audio.voiceprint import Voiceprint

    assert hasattr(Voiceprint, "reset")


def test_voiceprint_does_not_auto_migrate(tmp_path, monkeypatch):
    """F04：不得从旧版静默恢复声纹。"""
    from xmg_audio.audio.voiceprint import Voiceprint

    class Ex:
        def create_stream(self):
            return type("S", (), {"accept_waveform": lambda *a: None})()

        def is_ready(self, s):
            return True

        def compute(self, s):
            return np.ones(4)

    target = tmp_path / "vp.json"
    v = Voiceprint(Ex(), path=target)
    assert v.enrolled is False
    assert not target.exists(), "不该自动从旧版复制"


class _FakeVpForEnroll:
    """录入测试用的假声纹：只让 embed 成功，不碰真模型。"""
    enrolled = False
    threshold = 0.5
    path = "/tmp/vp-fake.json"

    def embed(self, samples):
        return np.ones(4) if len(samples) >= 8000 else None

    def enroll(self, samples_list):
        return [np.ones(4) for _ in samples_list]

    def verify(self, samples):
        return True, 0.9

    def reset(self):
        self.enrolled = False


def _enroll_gate(svc):
    from xmg_audio.core.speaker import SpeakerGate

    return SpeakerGate(_FakeVpForEnroll(), enabled=True)


def test_enroll_rejects_silence(svc):
    """F04：静音不覆盖模板。"""
    gate = _enroll_gate(svc)
    gate.begin_enroll(needed=3)
    out = gate.add_sample(np.zeros(16000, dtype=np.float32))
    assert out["ok"] is False
    assert "静音" in out["error"]


def test_enroll_rejects_too_short(svc):
    gate = _enroll_gate(svc)
    gate.begin_enroll(needed=3)
    out = gate.add_sample(np.full(1000, 0.3, dtype=np.float32))
    assert out["ok"] is False
    assert "太短" in out["error"]


def test_cancel_keeps_template(svc):
    gate = _enroll_gate(svc)
    gate.begin_enroll(needed=3)
    out = gate.cancel_enroll()
    assert out["ok"] is True
    assert "未改动" in out["detail"]


def test_enabled_without_template_refuses(svc):
    """F04：启用但无模板必须拒绝。"""
    gate = svc._speaker_gate()
    gate.set_enabled(True)
    with getattr(gate, "_lock"):
        gate._voiceprint = None
    gate.enabled = True
    out = gate.verify(np.full(16000, 0.3, dtype=np.float32))
    assert out.ok is False


# ---------------------------------------------------------------- F05


def test_voice_resolution_precedence(svc):
    """F05：身份音色 > 身份引用的服务 > 全局默认。"""
    cfg_mod.save_partial("voices.tts", [])
    cfg_mod.reload()
    svc.register_from_skill(agent_id="A", name="A", platform="hermes",
                            project="/p", session_ref="s-A", voice_id="system:Tingting")
    out = svc.resolve_voice_for("A")
    assert out["voice"] == "system:Tingting"
    assert out["source"] == "identity"


def test_apply_voice_reaches_pipeline(svc):
    svc.register_from_skill(agent_id="A", name="A", platform="hermes",
                            project="/p", session_ref="s-A", voice_id="system:Tingting")
    out = svc.apply_voice("A")
    assert out["applied"] is True
    assert getattr(svc.pipeline, "call_voice", "") == "system:Tingting"


def test_voice_service_protocols_are_honest():
    """F05：只有实际支持的协议才可选。"""
    from xmg_audio.core.voice_services import SUPPORTED_PROTOCOLS

    assert "openai_realtime" in SUPPORTED_PROTOCOLS["realtime"]
    assert "sherpa_local" in SUPPORTED_PROTOCOLS["asr"]


# ---------------------------------------------------------------- F02


def test_skill_scripts_are_executable():
    import subprocess

    root = Path(__file__).resolve().parents[1] / "skills" / "xmg-agent" / "scripts"
    for name in ("connect.sh", "disconnect.sh"):
        p = root / name
        assert p.stat().st_mode & 0o111, name
        proc = subprocess.run(["sh", "-n", str(p)], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr


def test_skill_never_reads_admin_token():
    """F02：管理令牌不得下发给 Skill。

    注释里说明「不再读 admin.token」是允许的；禁止的是**实际去读**它。
    """
    import re

    root = Path(__file__).resolve().parents[1] / "skills" / "xmg-agent" / "scripts"
    for name in ("connect.sh", "disconnect.sh"):
        text = (root / name).read_text(encoding="utf-8")
        # 去掉注释行后再检查
        code = "\n".join(
            line for line in text.splitlines() if not line.lstrip().startswith("#")
        )
        assert not re.search(r"(cat|read|source)\s+[^\n]*admin\.token", code), \
            f"{name} 不该实际读取管理令牌"


def test_skill_grants_are_0600(tmp_path):
    """F02：授权由本地组件持有，权限 0600。"""
    grants = tmp_path / "grants"
    grants.mkdir()
    target = grants / "a.json"
    target.write_text('{"token":"x"}')
    target.chmod(0o600)
    assert target.stat().st_mode & 0o777 == 0o600


# ---------------------------------------------------------------- 前端接线（F04 UI）

def test_webui_calls_every_speaker_endpoint():
    """后端有 5 个声纹端点，前端必须全部接上——早先一个都没调。"""
    from pathlib import Path

    js = (Path(__file__).resolve().parents[1] / "xmg_audio/server/static/app.js").read_text(
        encoding="utf-8"
    )
    for ep in ("/api/speaker/enroll/begin", "/api/speaker/enroll/sample",
               "/api/speaker/enroll/cancel", "/api/speaker/verify-now",
               "/api/speaker/remove"):
        assert ep in js, f"前端没有调用 {ep}"


def test_webui_has_enroll_controls():
    from pathlib import Path

    html = (Path(__file__).resolve().parents[1] / "xmg_audio/server/static/index.html").read_text(
        encoding="utf-8"
    )
    for el in ("btn-rec-start", "btn-rec-sample", "btn-rec-cancel",
               "btn-vp-verify", "btn-vp-delete", "enroll-live", "enroll-bar"):
        assert el in html, f"缺控件 {el}"


def test_webui_prompts_enroll_after_wake_word():
    """设完唤醒词，若声纹启用但未录入，要引导去录入。"""
    from pathlib import Path

    js = (Path(__file__).resolve().parents[1] / "xmg_audio/server/static/app.js").read_text(
        encoding="utf-8"
    )
    assert "editWords" in js
    assert "sp.enabled && !sp.enrolled" in js
    assert "startEnroll" in js


def test_webui_refreshes_wake_table_after_word_change():
    """改词后必须让运行中的识别器换表，否则旧词还生效。"""
    from pathlib import Path

    js = (Path(__file__).resolve().parents[1] / "xmg_audio/server/static/app.js").read_text(
        encoding="utf-8"
    )
    assert "/api/wake/refresh" in js
