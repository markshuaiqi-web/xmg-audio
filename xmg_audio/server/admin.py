"""仅面向管理用途的本机 HTTP 服务（W01/W09）。

安全模型（任务卡要求「限制管理接口的来源与访问权限」）：

1. 只绑 `127.0.0.1`（或配置指定的回环地址）。
2. 校验 `Host`：防止 DNS rebinding 把外部域名指到本机端口。
3. 校验 `Origin`：浏览器跨站请求默认拒绝，只放行同源与无 Origin（curl/CLI）。
4. 写操作要求 `X-XMG-Token`：令牌存 0600 文件，页面由服务端注入。
5. **MCP 权限与管理权限分离**：MCP 用自己的限定授权，拿不到管理令牌。

音频不在这里处理——浏览器只发指令，音频在服务进程内。
"""
from __future__ import annotations

import logging
import os
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from typing import Any
from urllib.parse import urlparse

from ..platform import listener, paths

_log = logging.getLogger("xmg.server")

__all__ = ["AdminServer", "ensure_token"]

TOKEN_FILE = "admin.token"
TOKEN_HEADER = "X-XMG-Token"
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def ensure_token(directory: Path | None = None) -> str:
    """取（必要时生成）管理令牌，权限 0600。

    落在数据目录而不是每次启动新生成：服务重启后已打开的页面不必重新登录。
    """
    target = (directory or paths.data_dir()) / TOKEN_FILE
    try:
        existing = target.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    except OSError:
        pass
    token = secrets.token_urlsafe(32)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(token + "\n", encoding="utf-8")
        os.chmod(target, 0o600)
    except OSError as exc:
        _log.warning("无法保存管理令牌：%s，本次仅内存有效", exc)
    return token


class _LocalServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        listener.prepare(self)
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class AdminServer:
    """管理接口服务。`start()` 后在后台线程跑。"""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        token: str | None = None,
        allowed_hosts: list[str] | None = None,
        require_token: bool = True,
    ) -> None:
        self.host = host
        self.port = port
        self.token = token or ensure_token()
        self.allowed_hosts = {h.lower() for h in (allowed_hosts or [])} | _LOOPBACK
        self.require_token = require_token
        #: 由 service.app 注入：提供状态、拨号、挂断等操作的宿主对象
        self.service: Any = None
        self._httpd: _LocalServer | None = None
        self._thread: threading.Thread | None = None

    # ---------------------------------------------------------------- 生命周期

    def start(self) -> int:
        if self._httpd is not None:
            return self.port
        handler = _make_handler(self)
        httpd = _LocalServer((self.host, self.port), handler)
        self._httpd = httpd
        self.port = httpd.server_address[1]
        self._thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="xmg-admin",
            daemon=True,
        )
        self._thread.start()
        _log.info("管理接口已启动 http://%s:%d", self.host, self.port)
        return self.port

    def stop(self) -> None:
        httpd, self._httpd = self._httpd, None
        if httpd is None:
            return
        try:
            httpd.shutdown()
            httpd.server_close()
        finally:
            if self._thread is not None:
                self._thread.join(timeout=2.0)
                self._thread = None
        _log.info("管理接口已停止")

    @property
    def running(self) -> bool:
        return self._httpd is not None

    # ---------------------------------------------------------------- 安全

    def host_allowed(self, header_host: str) -> bool:
        """校验 Host（含端口），防 DNS rebinding。"""
        raw = (header_host or "").strip().lower()
        if not raw:
            return False
        host = raw.rsplit(":", 1)[0] if not raw.startswith("[") else raw.split("]")[0] + "]"
        return host.replace("[", "").replace("]", "") in {h.strip("[]") for h in self.allowed_hosts}

    def origin_allowed(self, origin: str) -> bool:
        """同源放行；无 Origin（curl/CLI/MCP）放行；其他一律拒绝。"""
        if not origin or origin == "null":
            return True
        try:
            parsed = urlparse(origin)
        except ValueError:
            return False
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower()
        return host in {h.strip("[]") for h in self.allowed_hosts}

    def token_ok(self, provided: str) -> bool:
        if not self.require_token:
            return True
        # 常量时间比较，避免时序侧信道
        return secrets.compare_digest(provided or "", self.token)


def _make_handler(server: AdminServer) -> type[BaseHTTPRequestHandler]:
    from .routes import AdminHandler

    class Handler(AdminHandler):
        admin = server

    return Handler
