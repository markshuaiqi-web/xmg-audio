"""W07：保留自定义语音模型，允许用户自带 API Key。

验收要求：
- 三类配置（ASR/TTS/Realtime）独立凭据、可各建多条
- 新增/编辑/复制非敏感参数/测试/切换/删除
- 被引用删除前列出影响并要求改选
- 每种类型落实至少一种可用协议；只有地址框不算协议已实现
- 凭据写入系统凭据库或受限本地存储
- 前端提交后清空明文，只显示是否已配置和脱敏标识
- 编辑留空保留，替换和清除需明确操作
- 禁止在读取接口/网页存储/异常/日志/导出/Skill/MCP/Agent 上下文暴露密钥
- 更换端点不得静默沿用旧 Key
"""
from __future__ import annotations

import json

import pytest

from xmg_audio import config as cfg_mod
from xmg_audio.core.credentials import (
    CredentialStore,
    mask_secret,
    redact,
)
from xmg_audio.core.identity import IdentityStore
from xmg_audio.core.voice_services import (
    KINDS,
    PROTOCOLS,
    SUPPORTED_PROTOCOLS,
    VoiceServiceError,
    VoiceServiceRegistry,
)


@pytest.fixture
def creds(tmp_path):
    """文件后备存储（测试环境不用真实 Keychain）。"""
    return CredentialStore(data_dir=tmp_path / "cred", force_file=True)


@pytest.fixture
def registry(cfg_dir, creds):
    cfg_mod.save_partial("voices.asr", [])
    cfg_mod.save_partial("voices.tts", [])
    cfg_mod.save_partial("voices.realtime", [])
    cfg_mod.reload()
    return VoiceServiceRegistry(credentials=creds)


# ---------------------------------------------------------------- 脱敏


def test_mask_never_reveals_full_secret():
    secret = "sk-abcdefghijklmnopqrstuvwxyz"
    masked = mask_secret(secret)
    assert masked != secret
    assert "abcdefghij" not in masked
    assert "…" in masked


def test_mask_short_secret_fully_hidden():
    assert mask_secret("abc") == "•••"
    assert mask_secret("") == ""


def test_redact_removes_nested_secrets():
    payload = {
        "name": "ok",
        "api_key": "super-secret-value",
        "nested": {"token": "another-secret", "plain": "fine"},
        "list": [{"secret": "deep-secret"}],
    }
    out = redact(payload)
    dumped = json.dumps(out)
    assert "super-secret-value" not in dumped
    assert "another-secret" not in dumped
    assert "deep-secret" not in dumped
    assert out["name"] == "ok"
    assert out["nested"]["plain"] == "fine"


# ---------------------------------------------------------------- 凭据存储


def test_credential_roundtrip(creds):
    creds.set("xmg:tts:test", "my-secret-key")
    assert creds.get("xmg:tts:test") == "my-secret-key"
    assert creds.has("xmg:tts:test")


def test_credential_file_is_0600(creds, tmp_path):
    creds.set("ref", "value")
    path = tmp_path / "cred" / "credentials.json"
    assert path.is_file()
    mode = path.stat().st_mode & 0o777
    assert mode == 0o600, f"权限应为 0600，实际 {oct(mode)}"


def test_credential_never_in_config_yaml(registry, cfg_dir):
    """密钥不能进 config.yaml。"""
    registry.add({"kind": "tts", "protocol": "openai_tts", "name": "我的 TTS",
                  "base_url": "https://api.example.com/v1"}, secret="sk-should-not-persist")
    raw = (cfg_dir / "config.yaml").read_text(encoding="utf-8")
    assert "sk-should-not-persist" not in raw, "密钥泄漏进配置文件！"
    assert "credential_ref" in raw, "应只存引用名"


def test_status_has_no_plaintext(creds):
    creds.set("r", "secret-value-here")
    status = creds.status("r")
    payload = status.to_dict()
    assert payload["configured"] is True
    assert "secret-value-here" not in json.dumps(payload)


def test_clear_secret(creds):
    creds.set("r", "v")
    creds.clear("r")
    assert creds.has("r") is False


def test_empty_secret_on_set_keeps_existing(creds):
    """编辑留空 = 保留。"""
    creds.set("r", "original")
    creds.set("r", "")
    assert creds.get("r") == "original", "留空不能把已有密钥清掉"


# ---------------------------------------------------------------- 三类分区


def test_three_kinds_are_separate(registry):
    assert KINDS == ("asr", "tts", "realtime")
    registry.add({"kind": "tts", "protocol": "system_say", "name": "系统"})
    registry.add({"kind": "asr", "protocol": "sherpa_local", "name": "本地"})
    registry.add({"kind": "realtime", "protocol": "openai_realtime", "name": "实时",
                  "base_url": "https://api.example.com/v1"}, secret="k")
    assert len(registry.list("tts")) == 1
    assert len(registry.list("asr")) == 1
    assert len(registry.list("realtime")) == 1
    assert len(registry.list()) == 3


def test_multiple_per_kind_allowed(registry):
    registry.add({"kind": "tts", "protocol": "system_say", "name": "系统"})
    registry.add({"kind": "tts", "protocol": "edge_tts", "name": "Edge"})
    assert len(registry.list("tts")) == 2


# ---------------------------------------------------------------- 协议必须已实现


def test_unknown_protocol_rejected(registry):
    """只有地址框不算协议已实现。"""
    with pytest.raises(VoiceServiceError) as exc:
        registry.add({"kind": "tts", "protocol": "custom_url", "name": "瞎填",
                      "base_url": "http://x"})
    assert "不支持协议" in str(exc.value)
    assert "已实现的协议" in str(exc.value)


def test_every_kind_has_supported_protocol(registry):
    """每种类型至少一种协议已实现。"""
    for kind in KINDS:
        assert SUPPORTED_PROTOCOLS.get(kind), f"{kind} 没有已实现协议"
        assert kind in PROTOCOLS or any(
            d["kind"] == kind for d in PROTOCOLS.values()
        ), f"{kind} 缺协议说明"


def test_protocol_details_say_if_needs_key(registry):
    details = registry.protocols()["details"]
    for proto, info in details.items():
        assert info.get("needs_key") in ("yes", "no"), proto
        assert info.get("label"), proto
        assert info.get("note"), proto


def test_protocols_endpoint_lists_supported(registry):
    info = registry.protocols()
    assert set(info["kinds"]) == set(KINDS)
    for kind in KINDS:
        assert info["supported"][kind], kind


# ---------------------------------------------------------------- CRUD


def test_add_requires_key_for_key_protocol(registry):
    svc = registry.add({"kind": "tts", "protocol": "openai_tts", "name": "需要 Key",
                        "base_url": "https://api.x.com/v1"})
    assert svc["credential_ref"], "需要 Key 的协议应自动生成引用名"
    assert svc["credential_configured"] is False


def test_add_with_secret_marks_configured(registry):
    svc = registry.add({"kind": "tts", "protocol": "openai_tts", "name": "有 Key",
                        "base_url": "https://api.x.com/v1"}, secret="sk-123456789")
    assert svc["credential_configured"] is True
    assert "sk-123456789" not in json.dumps(svc)


def test_duplicate_service_id_rejected(registry):
    registry.add({"kind": "tts", "protocol": "system_say", "name": "A", "service_id": "same"})
    with pytest.raises(VoiceServiceError):
        registry.add({"kind": "tts", "protocol": "edge_tts", "name": "B", "service_id": "same"})


def test_update_keeps_secret_when_blank(registry):
    svc = registry.add({"kind": "tts", "protocol": "openai_tts", "name": "T",
                        "base_url": "https://a.example.com/v1"}, secret="key-1")
    registry.update(svc["service_id"], {"model": "new-model"})
    assert registry.list("tts")[0]["credential_configured"] is True, "留空应保留密钥"


def test_endpoint_change_clears_old_key(registry):
    """更换端点不得静默沿用旧 Key。"""
    svc = registry.add({"kind": "tts", "protocol": "openai_tts", "name": "T",
                        "base_url": "https://old.example.com/v1"}, secret="old-key-123")
    assert svc["credential_configured"] is True
    out = registry.update(svc["service_id"], {"base_url": "https://new.example.com/v1"})
    assert out["credential_configured"] is False, "换端点后旧 Key 必须清除"
    assert out.get("credential_cleared") is True
    assert "旧密钥已清除" in out.get("note", "")


def test_endpoint_change_with_new_key_keeps_new(registry):
    svc = registry.add({"kind": "tts", "protocol": "openai_tts", "name": "T",
                        "base_url": "https://old.example.com/v1"}, secret="old-key-123")
    out = registry.update(svc["service_id"], {"base_url": "https://new.example.com/v1"},
                          secret="new-key-456")
    assert out["credential_configured"] is True
    assert out.get("credential_cleared") is False


def test_remove_service(registry):
    svc = registry.add({"kind": "tts", "protocol": "system_say", "name": "T"})
    out = registry.remove(svc["service_id"])
    assert out["ok"] is True
    assert registry.get(svc["service_id"]) is None


def test_remove_referenced_lists_impact(registry):
    """被引用时删除要先列出影响。"""
    svc = registry.add({"kind": "tts", "protocol": "system_say", "name": "T"})
    IdentityStore().upsert_identity({
        "agent_id": "A", "name": "小禾", "voice_service": svc["service_id"], "source": "user",
    })
    out = registry.remove(svc["service_id"])
    assert out["ok"] is False
    assert out["blocked"] is True
    assert any(r["agent_id"] == "A" for r in out["referenced_by"])
    assert out["next_step"]
    # 强制删除
    forced = registry.remove(svc["service_id"], force=True)
    assert forced["ok"] is True


def test_set_default_is_exclusive(registry):
    a = registry.add({"kind": "tts", "protocol": "system_say", "name": "A", "default": True})
    b = registry.add({"kind": "tts", "protocol": "edge_tts", "name": "B"})
    registry.set_default(b["service_id"])
    listed = {s["service_id"]: s for s in registry.list("tts")}
    assert listed[b["service_id"]]["default"] is True
    assert listed[a["service_id"]]["default"] is False


def test_default_for_falls_back_to_first_enabled(registry):
    a = registry.add({"kind": "tts", "protocol": "system_say", "name": "A"})
    default = registry.default_for("tts")
    assert default is not None
    assert default.service_id == a["service_id"]


def test_clone_copies_nonsensitive_only(registry):
    svc = registry.add({"kind": "tts", "protocol": "openai_tts", "name": "T",
                        "base_url": "https://a.example.com/v1", "model": "m1"},
                       secret="secret-key-xyz")
    copy = registry.clone(svc["service_id"])
    assert copy["base_url"] == "https://a.example.com/v1"
    assert "secret-key-xyz" not in json.dumps(copy)
    assert copy["service_id"] != svc["service_id"]
    assert "未复制明文" in copy.get("note", "")


def test_disable_service(registry):
    svc = registry.add({"kind": "tts", "protocol": "system_say", "name": "T"})
    registry.update(svc["service_id"], {"enabled": False})
    assert registry.list("tts")[0]["enabled"] is False


def test_clear_secret_explicit(registry):
    svc = registry.add({"kind": "tts", "protocol": "openai_tts", "name": "T",
                        "base_url": "https://a.example.com/v1"}, secret="k-12345678")
    out = registry.clear_secret(svc["service_id"])
    assert out["credential_configured"] is False


# ---------------------------------------------------------------- 测试连接


def test_test_local_system_tts(registry):
    svc = registry.add({"kind": "tts", "protocol": "system_say", "name": "系统"})
    out = registry.test(svc["service_id"])
    assert out["protocol"] == "system_say"
    assert "detail" in out


def test_test_sherpa_reports_model_status(registry):
    svc = registry.add({"kind": "asr", "protocol": "sherpa_local", "name": "本地"})
    out = registry.test(svc["service_id"])
    assert "模型" in out["detail"]


def test_test_http_without_key_says_missing(registry):
    svc = registry.add({"kind": "tts", "protocol": "openai_tts", "name": "T",
                        "base_url": "https://a.example.com/v1"})
    out = registry.test(svc["service_id"])
    assert out["ok"] is False
    assert out.get("needs_key") is True


def test_test_unreachable_reports_error(registry):
    svc = registry.add({"kind": "tts", "protocol": "openai_tts", "name": "T",
                        "base_url": "http://127.0.0.1:1/v1"}, secret="k-12345678")
    out = registry.test(svc["service_id"])
    assert out["ok"] is False
    assert "连不上" in out["detail"] or "HTTP" in out["detail"]


def test_test_unknown_service(registry):
    with pytest.raises(VoiceServiceError):
        registry.test("nope")


# ---------------------------------------------------------------- 配置持久化


def test_services_persist_to_yaml(registry, cfg_dir):
    registry.add({"kind": "tts", "protocol": "system_say", "name": "落盘"})
    cfg = cfg_mod.reload()
    assert len(cfg.voices.tts) == 1
    raw = (cfg_dir / "config.yaml").read_text(encoding="utf-8")
    assert "system_say" in raw


def test_broken_service_record_is_skipped(registry, cfg_dir):
    cfg_mod.save_partial("voices.tts", [
        {"service_id": "good", "kind": "tts", "protocol": "system_say", "name": "好的"},
        {"name": "没有 id"},
        "不是字典",
    ])
    cfg_mod.reload()
    items = registry.list("tts")
    assert [s["service_id"] for s in items] == ["good"]


def test_unknown_kind_list_rejected(registry):
    with pytest.raises(VoiceServiceError):
        registry.list("nope")


# ---------------------------------------------------------------- 密钥不外泄


def test_list_never_returns_plaintext(registry):
    registry.add({"kind": "tts", "protocol": "openai_tts", "name": "T",
                  "base_url": "https://a.example.com/v1"}, secret="plaintext-key-99")
    listed = registry.list("tts")
    dumped = json.dumps(listed, ensure_ascii=False)
    assert "plaintext-key-99" not in dumped


def test_agent_context_excludes_secret(registry):
    """Agent 可见的上下文不能带密钥。"""
    registry.add({"kind": "tts", "protocol": "openai_tts", "name": "T",
                  "base_url": "https://a.example.com/v1"}, secret="agent-secret-77")
    # 模拟把服务摘要交给 Agent
    summary = [{k: v for k, v in s.items() if k not in ("credential_ref", "credential_masked")}
               for s in registry.list("tts")]
    assert "agent-secret-77" not in json.dumps(summary)
