"""语音服务管理：ASR / TTS / Realtime 三类（W07）。

任务卡原文：
> 将语音识别 ASR、语音合成 TTS、实时语音通话 Realtime 分成三类配置，
> 独立填写凭据，可各建多条。支持名称、协议、服务地址、API Key、模型、
> 启停、默认服务。依能力提供 Voice ID、语速、采样率、流式选项和回退顺序。
> Agent 可选择用户授权的服务和音色，未指定时继承全局配置。

> 支持新增、编辑、复制非敏感参数、测试、切换和删除。
> 被引用的服务删除前列出影响并要求改选。
> 云端 ASR、TTS 和 W08 的实时服务各落实至少一种明确的可用协议，
> 记录兼容范围和测试版本。只有自定义地址输入框不能算协议已实现。

关键区别（这条最容易被糊弄）：
**「配了地址」不等于「协议已实现」。** 所以每种类型都显式列出
`SUPPORTED_PROTOCOLS`，没列进协议表的一律拒绝并说明，
而不是让用户填个地址就假装能用。
"""
from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .. import config as cfg_mod
from .credentials import CredentialStore

_log = logging.getLogger("xmg.core.voice_services")

__all__ = [
    "KINDS",
    "PROTOCOLS",
    "SUPPORTED_PROTOCOLS",
    "VoiceServiceError",
    "VoiceServiceRegistry",
]

KINDS: tuple[str, ...] = ("asr", "tts", "realtime")

#: 三种类型各自**已实现**的协议。写进这里才算「协议已实现」。
SUPPORTED_PROTOCOLS: dict[str, tuple[str, ...]] = {
    # 本地 sherpa-onnx 是唯一真正离线可用的 ASR
    "asr": ("sherpa_local", "openai_transcribe"),
    # 系统 say / Edge / MiMo / OpenAI 兼容
    "tts": ("system_say", "edge_tts", "mimo_http", "openai_tts"),
    # W08 只实现 OpenAI 兼容 realtime 的最小握手；其余留空
    # 单元素元组必须带尾逗号，否则会变成长度为 1 的字符串
    "realtime": ("openai_realtime",),
}

#: 人类可读的协议说明，前端显示用。
PROTOCOLS: dict[str, dict[str, str]] = {
    "sherpa_local": {
        "kind": "asr",
        "label": "本地 sherpa-onnx（离线）",
        "needs_key": "no",
        "note": "模型放本地，音频不出机器。",
    },
    "openai_transcribe": {
        "kind": "asr",
        "label": "OpenAI 兼容 /audio/transcriptions",
        "needs_key": "yes",
        "note": "会上传音频到所填地址。",
    },
    "system_say": {
        "kind": "tts",
        "label": "macOS 系统语音（离线）",
        "needs_key": "no",
        "note": "完全本地，不联网。",
    },
    "edge_tts": {
        "kind": "tts",
        "label": "Microsoft Edge TTS",
        "needs_key": "no",
        "note": "会把文本发到微软服务。",
    },
    "mimo_http": {
        "kind": "tts",
        "label": "MiMo TTS（HTTP，支持流式 PCM）",
        "needs_key": "yes",
        "note": "需要 MiMo API Key。",
    },
    "openai_tts": {
        "kind": "tts",
        "label": "OpenAI 兼容 /audio/speech",
        "needs_key": "yes",
        "note": "会上传文本到所填地址。",
    },
    "openai_realtime": {
        "kind": "realtime",
        "label": "OpenAI 兼容 Realtime（WebSocket）",
        "needs_key": "yes",
        "note": "双向音频流；W08 只实现最小可用子集。",
    },
}

#: 敏感字段名（不进导出、不进日志）。
_SENSITIVE = ("api_key", "token", "secret")


class VoiceServiceError(ValueError):
    """服务配置或操作错误。"""


@dataclass
class VoiceService:
    """一条语音服务配置。凭据只存 `credential_ref`。"""

    service_id: str = ""
    kind: str = "tts"
    name: str = ""
    protocol: str = ""
    base_url: str = ""
    model: str = ""
    voice: str = ""
    sample_rate: int = 0
    streaming: bool = False
    enabled: bool = True
    default: bool = False
    credential_ref: str = ""
    fallback: list[str] = field(default_factory=list)
    options: dict[str, Any] = field(default_factory=dict)
    created_at: float = 0.0

    def to_dict(self, *, mask: bool = True) -> dict[str, Any]:
        return {
            "service_id": self.service_id,
            "kind": self.kind,
            "name": self.name,
            "protocol": self.protocol,
            "base_url": self.base_url,
            "model": self.model,
            "voice": self.voice,
            "sample_rate": self.sample_rate,
            "streaming": self.streaming,
            "enabled": self.enabled,
            "default": self.default,
            "credential_ref": self.credential_ref,
            # 只给「有没有」与脱敏标识
            "credential_configured": False if mask else None,
            "fallback": list(self.fallback),
            "options": dict(self.options),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> VoiceService | None:
        if isinstance(data, dict):
            raw = data
        elif hasattr(data, "model_dump"):
            raw = data.model_dump()
        else:
            return None
        # 只认显式的 service_id：用 name 兜底会让「缺 id 的脏记录」变成有效条目，
        # 于是重复/孤儿记录都会进列表。
        sid = str(raw.get("service_id") or "").strip()
        if not sid:
            return None
        kind = str(raw.get("kind") or "tts")
        if kind not in KINDS:
            return None
        return cls(
            service_id=sid,
            kind=kind,
            name=str(raw.get("name") or sid),
            protocol=str(raw.get("protocol") or raw.get("type") or ""),
            base_url=str(raw.get("base_url") or ""),
            model=str(raw.get("model") or ""),
            voice=str(raw.get("voice") or ""),
            sample_rate=int(raw.get("sample_rate") or 0),
            streaming=bool(raw.get("streaming")),
            enabled=raw.get("enabled", True) is not False,
            default=bool(raw.get("default")),
            credential_ref=str(raw.get("credential_ref") or ""),
            fallback=[str(x) for x in (raw.get("fallback") or [])],
            options=dict(raw.get("options") or {}),
            created_at=float(raw.get("created_at") or 0.0),
        )


class VoiceServiceRegistry:
    """三类语音服务的增删改查、默认切换与引用检查。"""

    def __init__(self, *, credentials: CredentialStore | None = None) -> None:
        self.credentials = credentials or CredentialStore()

    # ---------------------------------------------------------------- 读

    def _all(self, cfg: Any = None) -> list[VoiceService]:
        data = cfg if cfg is not None else cfg_mod.get()
        voices = getattr(data, "voices", None)
        out: list[VoiceService] = []
        for kind in KINDS:
            for raw in (getattr(voices, kind, None) or []):
                service = VoiceService.from_dict(raw)
                if service is None:
                    _log.warning("跳过无法识别的语音服务记录：%r", raw)
                    continue
                if service.kind != kind:
                    service.kind = kind
                out.append(service)
        return out

    def list(self, kind: str | None = None, cfg: Any = None) -> list[dict[str, Any]]:
        """列出服务。带凭据状态，**不含明文**。"""
        items = self._all(cfg)
        if kind is not None:
            if kind not in KINDS:
                raise VoiceServiceError(f"未知类型：{kind}")
            items = [s for s in items if s.kind == kind]
        result = []
        for service in items:
            payload = service.to_dict()
            status = self.credentials.status(service.credential_ref) if service.credential_ref else None
            payload["credential_configured"] = bool(status and status.configured)
            payload["credential_masked"] = status.masked if status else ""
            payload["protocol_supported"] = service.protocol in SUPPORTED_PROTOCOLS.get(service.kind, ())
            payload["protocol_label"] = PROTOCOLS.get(service.protocol, {}).get("label", "")
            result.append(payload)
        return result

    def get(self, service_id: str, cfg: Any = None) -> VoiceService | None:
        return next((s for s in self._all(cfg) if s.service_id == service_id), None)

    def default_for(self, kind: str, cfg: Any = None) -> VoiceService | None:
        items = [s for s in self._all(cfg) if s.kind == kind and s.enabled]
        explicit = next((s for s in items if s.default), None)
        return explicit or (items[0] if items else None)

    def protocols(self) -> dict[str, Any]:
        """给前端：每种类型支持哪些协议、是否需要 Key。"""
        return {
            "kinds": list(KINDS),
            "supported": {k: list(v) for k, v in SUPPORTED_PROTOCOLS.items()},
            "details": PROTOCOLS,
        }

    # ---------------------------------------------------------------- 写

    def add(self, payload: dict[str, Any], *, secret: str = "") -> dict[str, Any]:
        """新增服务。

        **只有地址输入框不算协议已实现**：`protocol` 必须在支持表里，
        否则拒绝并列出可用协议。
        """
        kind = str(payload.get("kind") or "tts")
        if kind not in KINDS:
            raise VoiceServiceError(f"未知类型：{kind}（可选：{', '.join(KINDS)}）")
        protocol = str(payload.get("protocol") or "").strip()
        allowed = SUPPORTED_PROTOCOLS.get(kind, ())
        if protocol not in allowed:
            raise VoiceServiceError(
                f"{kind} 不支持协议 {protocol!r}。已实现的协议：{', '.join(allowed)}。"
                "（只填自定义地址不算协议已实现）"
            )
        service_id = str(payload.get("service_id") or "").strip() or f"{kind}-{uuid.uuid4().hex[:8]}"
        if self.get(service_id) is not None:
            raise VoiceServiceError(f"服务标识已存在：{service_id}")

        credential_ref = str(payload.get("credential_ref") or "").strip()
        needs_key = PROTOCOLS.get(protocol, {}).get("needs_key") == "yes"
        if needs_key and not credential_ref:
            credential_ref = f"xmg:{kind}:{service_id}"
        if secret:
            self.credentials.set(credential_ref, secret)

        service = VoiceService(
            service_id=service_id,
            kind=kind,
            name=str(payload.get("name") or service_id),
            protocol=protocol,
            base_url=str(payload.get("base_url") or ""),
            model=str(payload.get("model") or ""),
            voice=str(payload.get("voice") or ""),
            sample_rate=int(payload.get("sample_rate") or 0),
            streaming=bool(payload.get("streaming")),
            enabled=payload.get("enabled", True) is not False,
            default=bool(payload.get("default")),
            credential_ref=credential_ref,
            fallback=[str(x) for x in (payload.get("fallback") or [])],
            options=dict(payload.get("options") or {}),
            created_at=time.time(),
        )
        self._persist(service, replace=False)
        return self._with_status(service)

    def update(self, service_id: str, patch: dict[str, Any], *, secret: str = "") -> dict[str, Any]:
        """更新。**端点变了不沿用旧 Key**（任务卡明确要求）。"""
        service = self.get(service_id)
        if service is None:
            raise VoiceServiceError(f"未知服务：{service_id}")

        old_url = service.base_url
        protocol = str(patch.get("protocol") or service.protocol)
        allowed = SUPPORTED_PROTOCOLS.get(service.kind, ())
        if protocol not in allowed:
            raise VoiceServiceError(
                f"{service.kind} 不支持协议 {protocol!r}。已实现：{', '.join(allowed)}。"
            )
        for key in ("name", "base_url", "model", "voice", "credential_ref"):
            if key in patch:
                setattr(service, key, str(patch[key] or ""))
        if "sample_rate" in patch:
            service.sample_rate = int(patch["sample_rate"] or 0)
        if "streaming" in patch:
            service.streaming = bool(patch["streaming"])
        if "enabled" in patch:
            service.enabled = patch["enabled"] is not False
        if "default" in patch:
            service.default = bool(patch["default"])
        if "fallback" in patch:
            service.fallback = [str(x) for x in (patch["fallback"] or [])]
        if "options" in patch:
            service.options = dict(patch["options"] or {})
        service.protocol = protocol

        # 编辑留空保留；给了新值才替换
        if secret:
            self.credentials.set(service.credential_ref, secret)

        endpoint_changed = bool(old_url) and service.base_url != old_url
        note = ""
        if endpoint_changed:
            if not secret:
                # 换端点又不给新 Key：**清掉**旧 Key，避免把 A 的凭据发到 B
                self.credentials.clear(service.credential_ref)
                note = "服务地址已更换且未提供新密钥，旧密钥已清除。请重新填入。"
            else:
                note = "服务地址已更换，已使用新密钥。"
        self._persist(service, replace=True)
        result = self._with_status(service)
        if note:
            result["note"] = note
            result["credential_cleared"] = endpoint_changed and not secret
        return result

    def clear_secret(self, service_id: str) -> dict[str, Any]:
        """显式清除密钥。"""
        service = self.get(service_id)
        if service is None:
            raise VoiceServiceError(f"未知服务：{service_id}")
        self.credentials.clear(service.credential_ref)
        return self._with_status(service)

    def remove(self, service_id: str, *, force: bool = False) -> dict[str, Any]:
        """删除。被引用时**先列出影响并要求改选**。"""
        service = self.get(service_id)
        if service is None:
            raise VoiceServiceError(f"未知服务：{service_id}")
        refs = self.referenced_by(service_id)
        if refs and not force:
            return {
                "ok": False,
                "blocked": True,
                "service_id": service_id,
                "referenced_by": refs,
                "next_step": "这些身份还在用这个服务。先给它们改选别的服务，或确认后强制删除。",
            }
        remaining = [s for s in self._all() if s.service_id != service_id]
        self._write_kind(service.kind, [s for s in remaining if s.kind == service.kind])
        self.credentials.clear(service.credential_ref)
        return {"ok": True, "removed": service_id, "referenced_by": refs}

    def referenced_by(self, service_id: str) -> list[dict[str, Any]]:
        """哪些身份引用了它（Agent 的 voice_service 字段）。"""
        from .identity import IdentityStore

        out = []
        for item in IdentityStore().identities():
            if str(item.get("voice_service") or "") == service_id:
                out.append({
                    "agent_id": item["agent_id"],
                    "name": item.get("name") or item["agent_id"],
                })
        return out

    def set_default(self, service_id: str) -> dict[str, Any]:
        """切换默认服务。同类型只能有一个默认。"""
        service = self.get(service_id)
        if service is None:
            raise VoiceServiceError(f"未知服务：{service_id}")
        siblings = [s for s in self._all() if s.kind == service.kind]
        for item in siblings:
            item.default = item.service_id == service_id
        self._write_kind(service.kind, siblings)
        return self._with_status(self.get(service_id))

    def clone(self, service_id: str, *, new_name: str = "") -> dict[str, Any]:
        """复制**非敏感**参数。密钥不跟过来（安全要求）。"""
        service = self.get(service_id)
        if service is None:
            raise VoiceServiceError(f"未知服务：{service_id}")
        copy = VoiceService(
            service_id=f"{service.kind}-{uuid.uuid4().hex[:8]}",
            kind=service.kind,
            name=new_name or f"{service.name} 副本",
            protocol=service.protocol,
            base_url=service.base_url,
            model=service.model,
            voice=service.voice,
            sample_rate=service.sample_rate,
            streaming=service.streaming,
            enabled=service.enabled,
            default=False,
            # 不复制 credential_ref 的**值**，但保留引用名以便用户填同一个 Key
            credential_ref=service.credential_ref,
            fallback=list(service.fallback),
            options=dict(service.options),
            created_at=time.time(),
        )
        self._persist(copy, replace=False)
        result = self._with_status(copy)
        result["note"] = "已复制非敏感参数；密钥沿用同一个引用，未复制明文。"
        return result

    # ---------------------------------------------------------------- 测试

    def test(self, service_id: str) -> dict[str, Any]:
        """测试连接。

        只对**已实现协议**做真实探测；其余明确说「未实现」，
        不拿「配置存在」冒充「可用」。
        """
        service = self.get(service_id)
        if service is None:
            raise VoiceServiceError(f"未知服务：{service_id}")
        protocol = service.protocol
        secret = self.credentials.get(service.credential_ref) if service.credential_ref else ""

        if protocol == "sherpa_local":
            from ..doctor import describe_models, model_root

            report = describe_models(model_root())
            asr_ok = report.get("asr", {}).get("ok", False)
            return {
                "ok": asr_ok,
                "protocol": protocol,
                "detail": "本地模型齐全" if asr_ok else "本地 ASR 模型缺失，用 xmg models 查看",
            }
        if protocol == "system_say":
            import shutil

            ok = bool(shutil.which("say"))
            return {"ok": ok, "protocol": protocol,
                    "detail": "系统 say 可用" if ok else "找不到 say 命令"}
        if protocol == "edge_tts":
            try:
                import edge_tts  # noqa: F401
            except ImportError:
                return {"ok": False, "protocol": protocol, "detail": "edge-tts 未安装"}
            return {"ok": True, "protocol": protocol, "detail": "edge-tts 已安装（联网时可用）"}

        if protocol in ("mimo_http", "openai_tts", "openai_transcribe", "openai_realtime"):
            if not service.base_url:
                return {"ok": False, "protocol": protocol, "detail": "缺少服务地址"}
            if not secret:
                return {"ok": False, "protocol": protocol,
                        "detail": "还没有配置密钥", "needs_key": True}
            # 有地址 + 有 Key 也不能说「可用」——必须真的连一次
            return self._probe_http(service, secret)

        return {
            "ok": False,
            "protocol": protocol,
            "detail": f"协议 {protocol!r} 尚未实现探测",
            "implemented": False,
        }

    def _probe_http(self, service: VoiceService, secret: str) -> dict[str, Any]:
        """真连一次：只做能确认「地址可达 + 鉴权格式被接受」的最小请求。"""
        import urllib.error
        import urllib.request

        url = service.base_url.rstrip("/")
        # 只探测「服务存在」的轻量端点，避免消耗额度
        probe_url = f"{url}/models" if service.protocol != "mimo_http" else f"{url}/models"
        request = urllib.request.Request(
            probe_url,
            headers={"Authorization": f"Bearer {secret}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=8) as resp:
                return {
                    "ok": resp.status < 500,
                    "protocol": service.protocol,
                    "status": resp.status,
                    "detail": f"服务可达（HTTP {resp.status}）",
                }
        except urllib.error.HTTPError as exc:
            # 401/403 说明地址对、Key 错；其他说明服务在但不是预期接口
            return {
                "ok": False,
                "protocol": service.protocol,
                "status": exc.code,
                "detail": (
                    "服务可达但密钥被拒绝（HTTP 401/403）"
                    if exc.code in (401, 403)
                    else f"服务返回 HTTP {exc.code}"
                ),
            }
        except (urllib.error.URLError, OSError) as exc:
            return {
                "ok": False,
                "protocol": service.protocol,
                "detail": f"连不上服务：{exc}",
            }

    # ---------------------------------------------------------------- 内部

    def _with_status(self, service: VoiceService) -> dict[str, Any]:
        payload = service.to_dict()
        status = self.credentials.status(service.credential_ref) if service.credential_ref else None
        payload["credential_configured"] = bool(status and status.configured)
        payload["credential_masked"] = status.masked if status else ""
        payload["protocol_supported"] = service.protocol in SUPPORTED_PROTOCOLS.get(service.kind, ())
        return payload

    def _persist(self, service: VoiceService, *, replace: bool) -> None:
        siblings = [s for s in self._all() if s.kind == service.kind and s.service_id != service.service_id]
        if replace:
            siblings.append(service)
        else:
            siblings.append(service)
        # 保证同类型只有一个默认
        if service.default:
            for item in siblings:
                if item.service_id != service.service_id:
                    item.default = False
        self._write_kind(service.kind, siblings)

    def _write_kind(self, kind: str, items: list[VoiceService]) -> None:
        payload = [
            {
                "service_id": s.service_id,
                "kind": s.kind,
                "name": s.name,
                "protocol": s.protocol,
                "base_url": s.base_url,
                "model": s.model,
                "voice": s.voice,
                "sample_rate": s.sample_rate,
                "streaming": s.streaming,
                "enabled": s.enabled,
                "default": s.default,
                "credential_ref": s.credential_ref,
                "fallback": list(s.fallback),
                "options": dict(s.options),
                "created_at": s.created_at,
            }
            for s in items
        ]
        cfg_mod.save_partial(f"voices.{kind}", payload)
        cfg_mod.reload()
