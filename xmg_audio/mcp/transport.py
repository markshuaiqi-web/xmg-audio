"""MCP 传输层：Streamable HTTP（优先）+ stdio 转接（按需）。

为什么要两个：
- 桌面宿主（Hermes / WorkBuddy 这类 Electron 应用）更愿意连 HTTP，
  配置简单、不需要子进程管理。
- 有些客户端只支持 stdio 启动子进程，这时用 `xmg mcp-stdio` 把
  stdio 的每条消息转发到本机 HTTP 端点。

Streamable HTTP 的要点：
- `POST /mcp` 收 JSON-RPC，返回 `application/json`。
- 客户端可能一次发多条（batch），要按顺序返回。
- 通知（无 `id`）返回 202 且无消息体。
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from ..platform import listener
from .server import MCP_PROTOCOL_VERSION, McpServer

_log = logging.getLogger("xmg.mcp.transport")

__all__ = ["McpHttpServer", "run_stdio_bridge"]


class _McpHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        listener.prepare(self)
        from socketserver import TCPServer

        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def make_handler(server: McpServer, path: str = "/mcp", token: str = "") -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "XMG-MCP"

        def do_POST(self) -> None:  # noqa: N802
            if urlparse(self.path).path != path:
                self._send(404, {"error": "未知路径"})
                return
            # MCP 客户端不经浏览器，来源校验按「本机 + 可选 Bearer」处理。
            if token and not self._bearer_ok():
                self._send(401, {"error": "MCP 授权失败"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                self._send(400, {"error": "空请求"})
                return
            if length > 4_000_000:
                self._send(413, {"error": "请求过大"})
                return
            try:
                payload = json.loads(self.rfile.read(length))
            except ValueError:
                self._send(400, {"error": "请求体不是 JSON"})
                return

            if isinstance(payload, list):
                replies = [r for item in payload if (r := server.handle(item)) is not None]
                if not replies:
                    self._accepted()
                    return
                self._send(200, replies)
                return

            reply = server.handle(payload)
            if reply is None:
                self._accepted()
                return
            self._send(200, reply)

        def do_GET(self) -> None:  # noqa: N802
            """Streamable HTTP 允许 GET 建 SSE 流。这里只回报能力，不假装流式。"""
            if urlparse(self.path).path != path:
                self._send(404, {"error": "未知路径"})
                return
            self._send(200, {
                "server": "xmg-audio",
                "protocol": MCP_PROTOCOL_VERSION,
                "transport": "streamable-http",
                "note": "请用 POST 发送 JSON-RPC；本端点不提供服务端推送流。",
            })

        def do_DELETE(self) -> None:  # noqa: N802
            # 会话结束：MCP 客户端可能发 DELETE 结束 Streamable HTTP 会话
            self._accepted()

        # -------------------------------------------------------- 辅助

        def _bearer_ok(self) -> bool:
            header = self.headers.get("Authorization", "")
            return header.strip() == f"Bearer {token}"

        def _accepted(self) -> None:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt: str, *args: Any) -> None:
            _log.debug("mcp %s", fmt % args)

    return Handler


class McpHttpServer:
    """Streamable HTTP 端点。`start()` 之后跑在后台线程。"""

    def __init__(
        self,
        mcp: McpServer,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        path: str = "/mcp",
        token: str = "",
    ) -> None:
        self.mcp = mcp
        self.host = host
        self.port = port
        self.path = path
        self.token = token
        self._httpd: _McpHTTPServer | None = None
        self._thread: Any = None

    def start(self) -> int:
        import threading

        if self._httpd is not None:
            return self.port
        httpd = _McpHTTPServer((self.host, self.port), make_handler(self.mcp, self.path, self.token))
        self._httpd = httpd
        self.port = httpd.server_address[1]
        self._thread = threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, name="xmg-mcp", daemon=True
        )
        self._thread.start()
        _log.info("MCP 端点已启动 http://%s:%d%s", self.host, self.port, self.path)
        return self.port

    def stop(self) -> None:
        httpd, self._httpd = self._httpd, None
        if httpd is None:
            return
        httpd.shutdown()
        httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}{self.path}"


def run_stdio_bridge(url: str, *, token: str = "", stdin=None, stdout=None) -> int:
    """stdio → HTTP 转接：供只支持子进程的客户端使用。

    每读一行 JSON-RPC，转发到本机 HTTP 端点，把回复原样写回 stdout。
    不缓存、不重试：MCP 语义是同步请求-响应。
    """
    import sys

    source = stdin or sys.stdin
    sink = stdout or sys.stdout
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    for line in source:
        line = line.strip()
        if not line:
            continue
        try:
            json.loads(line)
        except ValueError:
            sink.write(json.dumps({
                "jsonrpc": "2.0", "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }) + "\n")
            sink.flush()
            continue

        request = urllib.request.Request(
            url, data=line.encode("utf-8"), headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as resp:
                body = resp.read()
                if resp.status == 202 or not body:
                    continue
                sink.write(body.decode("utf-8") + "\n")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            sink.write(json.dumps({
                "jsonrpc": "2.0", "id": None,
                "error": {"code": -32603, "message": f"HTTP {exc.code}: {detail[:200]}"},
            }) + "\n")
        except (urllib.error.URLError, OSError) as exc:
            sink.write(json.dumps({
                "jsonrpc": "2.0", "id": None,
                "error": {"code": -32603, "message": f"网关不可达：{exc}"},
            }) + "\n")
        sink.flush()
    return 0
