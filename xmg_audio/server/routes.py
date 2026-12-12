"""管理接口路由（W01 最小面，W09 扩展为五页）。

设计取舍：
- 与 OLD 的 `server/app.py` 相比，删掉了 pair/bootstrap、desktop 命令、avatar、
  agent profile 增删等桌面与旧架构专属路径。
- 保留 OLD 里真正通用、且被 WebUI 需要的能力：状态推送（SSE）、配置读写、
  音色试听、唤醒词管理。
- 所有写操作都要过 Host / Origin / Token 三道关。
"""
from __future__ import annotations

import json
import logging
import queue
import re
from http.server import BaseHTTPRequestHandler
from typing import Any
from urllib.parse import urlparse

from .. import config as cfg_mod
from ..platform import paths
from .admin import TOKEN_HEADER, AdminServer

_log = logging.getLogger("xmg.server.routes")

#: 免鉴权的只读端点：健康检查与页面外壳（页面本身要注入令牌）。
# 静态资源也在免令牌之列：浏览器加载 <link>/<script> 时不会带自定义头。
# 页面本身要注入令牌，app.js 由服务端替换占位符，所以资源公开不降低安全性。
_PUBLIC_PATHS = frozenset({"/health", "/", "/index.html", "/favicon.ico"})
_PUBLIC_PREFIXES = ("/static/",)
_STATIC_RE = re.compile(r"^/static/([A-Za-z0-9._-]{1,64})$")
_SERVICE_VERBS = frozenset({"start", "stop", "restart", "install", "uninstall", "status"})


class AdminHandler(BaseHTTPRequestHandler):
    """基类：`admin` 由 `_make_handler` 绑定。"""

    admin: AdminServer
    protocol_version = "HTTP/1.1"
    server_version = "XMG-WebUI"

    # ---------------------------------------------------------------- 安全门

    def _guard(self, *, write: bool) -> bool:
        admin = self.admin
        if not admin.host_allowed(self.headers.get("Host", "")):
            self._json(403, {"error": "Host 不在允许列表内"})
            return False
        origin = self.headers.get("Origin", "")
        if not admin.origin_allowed(origin):
            self._json(403, {"error": "跨站请求被拒绝"})
            return False
        target = self.path.split("?")[0]
        public = target in _PUBLIC_PATHS or target.startswith(_PUBLIC_PREFIXES)
        # SSE 走 EventSource，没法带自定义头，改用查询参数里的令牌（见 _sse_auth）
        if target == "/events":
            public = True
        if write or not public:
            provided = self.headers.get(TOKEN_HEADER, "")
            if not provided and target == "/events":
                from urllib.parse import parse_qs
                query = parse_qs(urlparse(self.path).query)
                provided = (query.get("token") or [""])[0]
            if not admin.token_ok(provided):
                self._json(401, {"error": "缺少或错误的管理令牌"})
                return False
        return True

    # ---------------------------------------------------------------- 方法

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if not self._guard(write=False):
            return
        if path in ("/", "/index.html"):
            self._html(_render_index(self.admin))
            return
        if path == "/health":
            self._json(200, {"ok": True, "version": _version(), "uptime": _uptime(self.admin)})
            return
        if path == "/state":
            self._json(200, _state_payload(self.admin))
            return
        if path == "/events":
            self._sse()
            return
        if path == "/api/config":
            self._json(200, _safe_config())
            return
        if path == "/api/agents":
            self._json(200, _agents_payload(self.admin))
            return
        if path == "/api/speaker":
            self._json(*_speaker_state(self.admin))
            return
        if path == "/api/voices":
            self._json(*_voices_list(self.admin))
            return
        if path == "/api/mcp/config":
            self._json(*_mcp_config(self.admin))
            return
        if path == "/api/wake":
            self._json(*_wake_state(self.admin))
            return
        if path == "/api/voices":
            self._json(*_voices_list(self.admin))
            return
        if path == "/api/audio":
            self._json(*_audio_state(self.admin))
            return
        if path == "/api/audio/devices":
            self._json(*_device_policy(self.admin, None))
            return
        if path == "/api/skill":
            self._json(*_skill_info(self.admin))
            return
        if path == "/skill.zip":
            self._skill_zip()
            return
        if path == "/api/voices/protocols":
            self._json(*_voice_protocols(self.admin))
            return
        if path == "/api/realtime":
            self._json(*_realtime_state(self.admin))
            return
        if path == "/api/mcp/config":
            self._json(*_mcp_config(self.admin))
            return
        match = _STATIC_RE.match(path)
        if match:
            self._static(match.group(1))
            return
        self._json(404, {"error": "未知路径"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if not self._guard(write=True):
            return
        try:
            body = self._read_json()
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return

        if path == "/api/agents/profile":
            self._json(*_update_profile(self.admin, body))
            return
        if path == "/api/agents/verify":
            self._json(*_verify_agent(self.admin, body))
            return
        if path == "/api/agents/enable":
            self._json(*_enable_agent(self.admin, body))
            return
        if path == "/api/agents/import-preview":
            self._json(*_import_preview(self.admin, body))
            return
        if path == "/api/agents/remove":
            self._json(*_remove_agent(self.admin, body))
            return
        if path == "/api/wake/refresh":
            self._json(*_wake_refresh(self.admin))
            return
        if path == "/api/wake/test":
            self._json(*_wake_test(self.admin, body))
            return
        if path == "/api/wake/validate":
            self._json(*_wake_validate(self.admin, body))
            return
        if path == "/api/speaker/enroll/begin":
            self._json(*_speaker_call(self.admin, "speaker_enroll_begin", body))
            return
        if path == "/api/speaker/enroll/sample":
            self._json(*_speaker_call(self.admin, "speaker_enroll_sample", body))
            return
        if path == "/api/speaker/enroll/cancel":
            self._json(*_speaker_call(self.admin, "speaker_enroll_cancel", body))
            return
        if path == "/api/speaker/verify-now":
            self._json(*_speaker_call(self.admin, "speaker_verify_now", body))
            return
        if path == "/api/speaker/remove":
            self._json(*_speaker_call(self.admin, "speaker_remove", body))
            return
        if path == "/api/audio/feature":
            self._json(*_audio_feature(self.admin, body))
            return
        if path == "/api/audio/devices":
            paused = body.get("paused") if "paused" in body else None
            self._json(*_device_policy(self.admin, paused))
            return
        if path == "/api/realtime/start":
            self._json(*_realtime_start(self.admin))
            return
        if path == "/api/realtime/stop":
            self._json(*_realtime_stop(self.admin))
            return
        if path == "/api/voices":
            self._json(*_voice_add(self.admin, body))
            return
        if path == "/api/voices/update":
            self._json(*_voice_update(self.admin, body))
            return
        if path == "/api/voices/remove":
            self._json(*_voice_remove(self.admin, body))
            return
        if path == "/api/voices/default":
            self._json(*_voice_default(self.admin, body))
            return
        if path == "/api/voices/clone":
            self._json(*_voice_clone(self.admin, body))
            return
        if path == "/api/voices/test":
            self._json(*_voice_test(self.admin, body))
            return
        if path == "/api/voices/clear-secret":
            self._json(*_voice_clear_secret(self.admin, body))
            return
        if path == "/api/speaker":
            self._json(*_set_speaker(self.admin, body))
            return
        if path == "/api/ticket":
            self._json(*_ticket(self.admin, body))
            return
        if path == "/api/hangup":
            self._json(*_hangup(self.admin))
            return
        if path == "/api/dial":
            self._json(*_dial(self.admin, body))
            return
        if path == "/api/listen":
            self._json(*_listen(self.admin, body))
            return
        if path == "/api/tts/preview":
            self._json(*_tts_preview(self.admin, body))
            return
        if path in ("/api/service/start", "/api/service/stop", "/api/service/restart"):
            verb = path.rsplit("/", 1)[-1]
            self._json(*_service_verb(self.admin, verb))
            return
        self._json(404, {"error": "未知路径"})

    # ---------------------------------------------------------------- 输出

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(raw)

    def _html(self, markup: str) -> None:
        raw = markup.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _static(self, name: str) -> None:
        target = paths.repo_root() / "xmg_audio" / "server" / "static" / name
        if not target.is_file():
            self._json(404, {"error": "静态资源不存在"})
            return
        raw = target.read_bytes()
        # app.js 里的令牌占位符必须**在服务时**替换：它是独立静态资源，
        # 不走 index 的渲染路径。不替换的话页面拿到的就是字面量 __XMG_TOKEN__，
        # 所有写操作都会被 401 拒绝。
        if name.endswith(".js") and b"__XMG_TOKEN__" in raw:
            raw = raw.replace(b"__XMG_TOKEN__", self.admin.token.encode("utf-8"))
        ctype = {
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".html": "text/html; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
        }.get(target.suffix, "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _skill_zip(self) -> None:
        """把 Skill 目录打成 zip 下载。不含任何用户数据。"""
        import io
        import zipfile

        root = _skill_dir()
        main = root / "SKILL.md"
        if not main.is_file():
            self._json(404, {"error": "Skill 未安装到本包内"})
            return
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            for item in sorted(root.rglob("*")):
                if not item.is_file():
                    continue
                # 只打相对路径，保持目录结构
                zf.write(item, str(item.relative_to(root.parent)))
        raw = buffer.getvalue()
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", 'attachment; filename="xmg-agent.zip"')
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _sse(self) -> None:
        """服务端推送：状态一变就发，避免前端高频轮询。"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        channel = _subscribe(self.admin)
        try:
            self._emit(self.wfile, _state_payload(self.admin))
            idle = 0
            while True:
                try:
                    snapshot = channel.get(timeout=1.0)
                    idle = 0
                except queue.Empty:
                    idle += 1
                    if idle > 30:  # ~30s 无变化就收尾，让浏览器自己重连
                        break
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                self._emit(self.wfile, snapshot)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            _unsubscribe(self.admin, channel)

    def _emit(self, stream: Any, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False)
        stream.write(f"data: {raw}\n\n".encode())
        stream.flush()

    # ---------------------------------------------------------------- 输入

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > 1_000_000:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw or b"{}")
        except ValueError as exc:
            raise ValueError("请求体不是 JSON") from exc
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return data

    def log_message(self, fmt: str, *args: Any) -> None:
        # 默认实现会把 URL 打进 stderr；这里压低到 debug，避免噪音与敏感串外泄。
        _log.debug("admin %s", fmt % args)


# ---------------------------------------------------------------- 辅助


def _version() -> str:
    from .. import __version__

    return __version__


def _uptime(admin: AdminServer) -> float:
    started = getattr(admin.service, "started_at", 0.0)
    import time

    return round(time.time() - started, 1) if started else 0.0


def _render_index(admin: AdminServer) -> str:
    target = paths.repo_root() / "xmg_audio" / "server" / "static" / "index.html"
    try:
        markup = target.read_text(encoding="utf-8")
    except OSError:
        return "<!doctype html><meta charset='utf-8'><p>WebUI 静态资源缺失</p>"
    # 令牌由服务端注入：浏览器不会自动带自定义头，页面必须拿到它才能写操作。
    return markup.replace("__XMG_TOKEN__", admin.token)


def _safe_config() -> dict[str, Any]:
    """脱敏后的配置快照。**绝不返回密钥明文。**"""
    try:
        cfg = cfg_mod.get()
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}
    return cfg_mod.redacted() if hasattr(cfg_mod, "redacted") else _redact(cfg.model_dump())


def _redact(data: Any) -> Any:
    secret_keys = {"api_key", "token", "secret", "password", "credential"}
    if isinstance(data, dict):
        return {
            k: ("***" if any(s in k.lower() for s in secret_keys) and data[k] else _redact(v))
            for k, v in data.items()
        }
    if isinstance(data, list):
        return [_redact(v) for v in data]
    return data


def _state_payload(admin: AdminServer) -> dict[str, Any]:
    service = admin.service
    if service is None:
        return {"ok": False, "error": "服务未就绪"}
    try:
        return service.state()
    except Exception as exc:  # noqa: BLE001 - 状态拼装失败不能把接口打 500
        _log.warning("拼装状态失败：%s", exc)
        return {"ok": False, "error": str(exc)}


def _agents_payload(admin: AdminServer) -> dict[str, Any]:
    service = admin.service
    if service is None:
        return {"ok": False, "error": "服务未就绪"}
    try:
        return {"agents": service.agents(), "pending": service.pending_pairs()}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def _subscribe(admin: AdminServer) -> queue.Queue[dict[str, Any]]:
    service = admin.service
    if service is None or not hasattr(service, "subscribe"):
        return queue.Queue()
    return service.subscribe()


def _unsubscribe(admin: AdminServer, channel: queue.Queue[dict[str, Any]]) -> None:
    service = admin.service
    if service is not None and hasattr(service, "unsubscribe"):
        service.unsubscribe(channel)


def _update_profile(admin: AdminServer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """用户修改身份资料。**用户修改优先，重连不得覆盖**。"""
    agent_id = str(body.get("agent_id") or "").strip()
    if not agent_id:
        return 400, {"error": "缺少 agent_id"}
    service = admin.service
    if service is None:
        return 503, {"error": "服务未就绪"}
    patch = {k: body[k] for k in ("name", "wake_words", "voice_id", "voice_service", "enabled")
             if k in body}
    if not patch:
        return 400, {"error": "没有要修改的字段"}
    from ..core.identity import IdentityStore

    store = IdentityStore()
    current = store.by_id(agent_id)
    if current is None:
        return 404, {"error": f"未知的 Agent：{agent_id}"}
    try:
        updated = store.upsert_identity({**current, **patch, "agent_id": agent_id,
                                         "source": "user"})
    except (cfg_mod.ConfigError, OSError, ValueError) as exc:
        return 500, {"error": f"保存失败：{exc}"}
    service.reload_agents()
    return 200, {"ok": True, "agent": updated}


def _verify_agent(admin: AdminServer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """显式「测试连接」。

    W02/W03：**只有这里成功才允许提升为可通话**。
    不做真实往返就不能标记——任务卡禁止把注册当通话成功。
    """
    agent_id = str(body.get("agent_id") or "").strip()
    if not agent_id:
        return 400, {"error": "缺少 agent_id"}
    service = admin.service
    if service is None:
        return 503, {"error": "服务未就绪"}
    from ..core.identity import IdentityStore, stage_meta

    store = IdentityStore()
    identity = store.by_id(agent_id)
    if identity is None:
        return 404, {"error": f"未知的 Agent：{agent_id}"}
    channel = store.channel_of(agent_id)
    if channel is None or not channel.get("session_ref"):
        reason, next_step = stage_meta("待绑定")
        return 409, {
            "ok": False,
            "stage": "待绑定",
            "reason": reason,
            "next_step": next_step,
            "detail": "还没有绑定原生会话，无法验证",
        }

    # 真实往返验证：把一句话送进通道，等回包。
    verifier = getattr(service, "verify_roundtrip", None)
    if not callable(verifier):
        return 501, {"ok": False, "stage": identity.get("stage"),
                     "detail": "本平台的可验证收发将在 W04 接入后可用"}
    try:
        result = verifier(agent_id)
    except Exception as exc:  # noqa: BLE001
        store.set_stage(agent_id, "失败", note=str(exc))
        service.reload_agents()
        return 502, {"ok": False, "stage": "失败", "detail": str(exc)}
    if result.get("ok"):
        service.mark_verified(agent_id)
        return 200, {"ok": True, "stage": "可通话", "detail": result.get("detail", "")}
    store.set_stage(agent_id, "失败", note=str(result.get("detail") or "验证失败"))
    service.reload_agents()
    return 502, {"ok": False, "stage": "失败", "detail": result.get("detail", "")}


def _enable_agent(admin: AdminServer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """启用/停用。停用立刻从可唤醒列表移除，**不动宿主会话**。"""
    agent_id = str(body.get("agent_id") or "").strip()
    if not agent_id:
        return 400, {"error": "缺少 agent_id"}
    enabled = bool(body.get("enabled", True))
    service = admin.service
    if service is None:
        return 503, {"error": "服务未就绪"}
    from ..core.identity import IdentityStore

    store = IdentityStore()
    if store.by_id(agent_id) is None:
        return 404, {"error": f"未知的 Agent：{agent_id}"}
    updated = store.set_enabled(agent_id, enabled)
    service.reload_agents()
    return 200, {"ok": True, "agent": updated}


def _remove_agent(admin: AdminServer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """移除绑定。**保留宿主历史**：只删网关侧关联。"""
    agent_id = str(body.get("agent_id") or "").strip()
    if not agent_id:
        return 400, {"error": "缺少 agent_id"}
    service = admin.service
    if service is None:
        return 503, {"error": "服务未就绪"}
    from ..core.identity import IdentityStore

    removed = IdentityStore().remove(agent_id)
    if not removed:
        return 404, {"error": f"未知的 Agent：{agent_id}"}
    if service.mcp is not None:
        service.mcp.tickets.revoke_agent(agent_id)
    service.reload_agents()
    return 200, {"ok": True, "removed": agent_id,
                 "note": "已移除网关侧绑定；宿主里的会话与历史未改动。"}


def _import_preview(admin: AdminServer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """旧配置导入**预览**。只返回候选，不写文件、不标记可通话。"""
    from ..core.identity import preview_legacy_import

    legacy = body.get("legacy")
    if not isinstance(legacy, dict):
        return 400, {"error": "缺少 legacy 配置对象"}
    return 200, preview_legacy_import(legacy)


def _speaker_call(admin: AdminServer, method: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """转发到服务上的声纹方法。缺方法就明确报错，不静默成功。"""
    service = admin.service
    if service is None:
        return 503, {"error": "服务未就绪"}
    fn = getattr(service, method, None)
    if not callable(fn):
        return 501, {"error": f"服务没有实现 {method}"}
    try:
        if method == "speaker_enroll_begin":
            return fn(needed=int(body.get("needed") or 3))
        return fn()
    except Exception as exc:  # noqa: BLE001
        _log.warning("声纹操作 %s 失败：%s", method, exc)
        return 500, {"error": f"操作失败：{exc}"}


def _audio_state(admin: AdminServer) -> tuple[int, dict[str, Any]]:
    service = admin.service
    if service is None:
        return 503, {"error": "服务未就绪"}
    return 200, service.audio_state()


def _audio_feature(admin: AdminServer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    service = admin.service
    if service is None:
        return 503, {"error": "服务未就绪"}
    name = str(body.get("name") or "").strip()
    if not name:
        return 400, {"error": "缺少 name"}
    return service.set_audio_feature(name, bool(body.get("enabled", False)))


def _device_policy(admin: AdminServer, paused: Any) -> tuple[int, dict[str, Any]]:
    service = admin.service
    if service is None:
        return 503, {"error": "服务未就绪"}
    value = None if paused is None else bool(paused)
    return 200, service.device_policy(paused=value)


def _skill_dir() -> Any:
    from ..platform import paths

    return paths.skills_dir() / "xmg-agent"


def _skill_info(admin: AdminServer) -> tuple[int, dict[str, Any]]:
    """Skill 信息：真实文件存在才报告可用。"""
    root = _skill_dir()
    main = root / "SKILL.md"
    scripts = sorted(p.name for p in (root / "scripts").glob("*") if p.is_file())
    refs = sorted(p.name for p in (root / "references").glob("*.md") if p.is_file())
    info = {
        "available": main.is_file(),
        "path": str(root),
        "files": [],
        "scripts": scripts,
        "references": refs,
        "download": "/skill.zip" if main.is_file() else "",
        "install": "下载 zip，解压到你的 Skill 目录；或直接读 SKILL.md 跑 scripts/connect.sh",
    }
    if main.is_file():
        info["files"] = [
            str(p.relative_to(root)) for p in sorted(root.rglob("*")) if p.is_file()
        ]
    return 200, info


def _realtime_state(admin: AdminServer) -> tuple[int, dict[str, Any]]:
    service = admin.service
    if service is None:
        return 503, {"error": "服务未就绪"}
    return 200, service.realtime_state()


def _realtime_start(admin: AdminServer) -> tuple[int, dict[str, Any]]:
    service = admin.service
    if service is None:
        return 503, {"error": "服务未就绪"}
    return service.start_realtime()


def _realtime_stop(admin: AdminServer) -> tuple[int, dict[str, Any]]:
    service = admin.service
    if service is None:
        return 503, {"error": "服务未就绪"}
    return service.stop_realtime()


def _voice_registry() -> Any:
    from ..core.voice_services import VoiceServiceRegistry

    return VoiceServiceRegistry()


def _voices_list(admin: AdminServer) -> tuple[int, dict[str, Any]]:
    """列出语音服务。**不含任何密钥明文**。"""
    try:
        return 200, {"services": _voice_registry().list()}
    except Exception as exc:  # noqa: BLE001
        return 500, {"error": f"读取失败：{exc}"}


def _voice_protocols(admin: AdminServer) -> tuple[int, dict[str, Any]]:
    """已实现的协议表。只填地址不算协议已实现。"""
    return 200, _voice_registry().protocols()


def _voice_add(admin: AdminServer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from ..core.voice_services import VoiceServiceError

    try:
        result = _voice_registry().add(body, secret=str(body.get("api_key") or body.get("secret") or ""))
    except VoiceServiceError as exc:
        return 400, {"error": str(exc)}
    except OSError as exc:
        return 500, {"error": f"保存失败：{exc}"}
    return 200, {"ok": True, "service": result}


def _voice_update(admin: AdminServer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from ..core.voice_services import VoiceServiceError

    service_id = str(body.get("service_id") or "").strip()
    if not service_id:
        return 400, {"error": "缺少 service_id"}
    patch = {k: v for k, v in body.items() if k not in ("service_id", "api_key", "secret")}
    try:
        result = _voice_registry().update(
            service_id, patch, secret=str(body.get("api_key") or body.get("secret") or "")
        )
    except VoiceServiceError as exc:
        return 404 if "未知服务" in str(exc) else 400, {"error": str(exc)}
    return 200, {"ok": True, "service": result}


def _voice_remove(admin: AdminServer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from ..core.voice_services import VoiceServiceError

    service_id = str(body.get("service_id") or "").strip()
    if not service_id:
        return 400, {"error": "缺少 service_id"}
    try:
        result = _voice_registry().remove(service_id, force=bool(body.get("force")))
    except VoiceServiceError as exc:
        return 404, {"error": str(exc)}
    return (200 if result.get("ok") else 409), result


def _voice_default(admin: AdminServer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from ..core.voice_services import VoiceServiceError

    service_id = str(body.get("service_id") or "").strip()
    if not service_id:
        return 400, {"error": "缺少 service_id"}
    try:
        return 200, {"ok": True, "service": _voice_registry().set_default(service_id)}
    except VoiceServiceError as exc:
        return 404, {"error": str(exc)}


def _voice_clone(admin: AdminServer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from ..core.voice_services import VoiceServiceError

    service_id = str(body.get("service_id") or "").strip()
    if not service_id:
        return 400, {"error": "缺少 service_id"}
    try:
        return 200, {"ok": True, "service": _voice_registry().clone(
            service_id, new_name=str(body.get("name") or ""))}
    except VoiceServiceError as exc:
        return 404, {"error": str(exc)}


def _voice_test(admin: AdminServer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from ..core.voice_services import VoiceServiceError

    service_id = str(body.get("service_id") or "").strip()
    if not service_id:
        return 400, {"error": "缺少 service_id"}
    try:
        return 200, _voice_registry().test(service_id)
    except VoiceServiceError as exc:
        return 404, {"error": str(exc)}


def _voice_clear_secret(admin: AdminServer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    from ..core.voice_services import VoiceServiceError

    service_id = str(body.get("service_id") or "").strip()
    if not service_id:
        return 400, {"error": "缺少 service_id"}
    try:
        return 200, {"ok": True, "service": _voice_registry().clear_secret(service_id)}
    except VoiceServiceError as exc:
        return 404, {"error": str(exc)}


def _wake_state(admin: AdminServer) -> tuple[int, dict[str, Any]]:
    service = admin.service
    if service is None:
        return 503, {"error": "服务未就绪"}
    return 200, service.wake_table()


def _wake_refresh(admin: AdminServer) -> tuple[int, dict[str, Any]]:
    """重建词表。失败返回 409 并保留旧版本。"""
    service = admin.service
    if service is None:
        return 503, {"error": "服务未就绪"}
    plan = service.refresh_wake_table()
    if not plan.get("ok"):
        return 409, plan
    return 200, plan


def _wake_test(admin: AdminServer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """命中测试。**不拨号**。"""
    service = admin.service
    if service is None:
        return 503, {"error": "服务未就绪"}
    word = str(body.get("word") or "").strip()
    if not word:
        return 400, {"error": "缺少 word"}
    return 200, service.wake_test(word)


def _wake_validate(admin: AdminServer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """保存前校验词表：重复、同音、近音、过短。"""
    from ..core.wake_routing import validate_wake_words

    words = body.get("words")
    if not isinstance(words, list):
        return 400, {"error": "words 必须是数组"}
    result = validate_wake_words([str(w) for w in words], agent_id=str(body.get("agent_id") or ""))
    status = 200 if result["ok"] else 409
    return status, result


def _speaker_state(admin: AdminServer) -> tuple[int, dict[str, Any]]:
    service = admin.service
    if service is None:
        return 503, {"error": "服务未就绪"}
    return 200, service.speaker_state()


def _set_speaker(admin: AdminServer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    service = admin.service
    if service is None:
        return 503, {"error": "服务未就绪"}
    try:
        return 200, service.set_speaker(
            enabled=body.get("enabled") if "enabled" in body else None,
            threshold=body.get("threshold") if "threshold" in body else None,
        )
    except (cfg_mod.ConfigError, OSError) as exc:
        return 500, {"error": f"保存失败：{exc}"}


def _ticket(admin: AdminServer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """签发一次性接入票据。

    只有点「添加 Agent」才调用——刷新页面**不会**生成票据（W09 明确要求）。
    """
    service = admin.service
    if service is None or service.mcp is None:
        return 503, {"error": "MCP 未启用"}
    agent_id = str(body.get("agent_id") or "").strip()
    channel_id = str(body.get("channel_id") or "").strip()
    try:
        record = service.mcp.tickets.create_ticket(agent_id, channel_id)
    except Exception as exc:  # noqa: BLE001
        return 500, {"error": f"签发失败：{exc}"}
    return 200, {
        "ticket": record["code"],
        "agent_id": record["agent_id"],
        "expires_at": int(record["expires_at"]),
        "ttl": service.mcp.tickets.ttl,
    }


def _mcp_config(admin: AdminServer) -> tuple[int, dict[str, Any]]:
    """给用户复制的真实 MCP 连接配置（不含任何管理令牌）。"""
    service = admin.service
    url = getattr(getattr(service, "mcp_http", None), "url", "")
    if not url:
        return 503, {"error": "MCP 未启用"}
    return 200, {
        "url": url,
        "transport": "streamable-http",
        "protocol": "2025-06-18",
        # 客户端可直接用的片段
        "hermes": f"hermes mcp add xmg-audio --url {url}",
        "json": {
            "mcpServers": {
                "xmg-audio": {"type": "http", "url": url}
            }
        },
        "stdio": "xmg mcp-stdio",
        "note": "这是通道接入端点，不授予管理权限；管理请在 WebUI 操作。",
    }


def _dial(admin: AdminServer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    service = admin.service
    agent_id = str(body.get("agent_id") or "").strip()
    if not agent_id:
        return 400, {"error": "缺少 agent_id"}
    if service is None:
        return 503, {"error": "服务未就绪"}
    return service.dial(agent_id)


def _hangup(admin: AdminServer) -> tuple[int, dict[str, Any]]:
    service = admin.service
    if service is None:
        return 503, {"error": "服务未就绪"}
    return service.hangup()


def _listen(admin: AdminServer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    service = admin.service
    if service is None:
        return 503, {"error": "服务未就绪"}
    want = bool(body.get("on", True))
    return service.set_listening(want)


def _tts_preview(admin: AdminServer, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    service = admin.service
    if service is None:
        return 503, {"error": "服务未就绪"}
    text = str(body.get("text") or "这是试听。").strip()[:200]
    voice = str(body.get("voice") or "").strip()
    return service.preview_tts(text, voice)


def _service_verb(admin: AdminServer, verb: str) -> tuple[int, dict[str, Any]]:
    """服务自操作。stop/restart 只能在自己的进程里做，外部靠 CLI。"""
    service = admin.service
    if service is None:
        return 503, {"error": "服务未就绪"}
    if verb == "status":
        return 200, _state_payload(admin)
    if verb == "stop":
        return service.request_stop()
    if verb == "restart":
        return service.request_restart()
    return 400, {"error": f"不支持的服务操作：{verb}"}
