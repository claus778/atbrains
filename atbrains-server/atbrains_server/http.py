#!/usr/bin/env python3
"""atbrains 统一 HTTP 服务（/v1 API + /mcp + 网页控制台静态页面）。

* 所有凭据与存储读写只在服务端进程内进行，绝不下发浏览器或客户端。
* /v1/* 与 /mcp 使用 `service-tokens.json` 的 Bearer 令牌（按 `<machine>|<agent>` 识别身份）。
* 网页控制台通过 `X-Auth-Token` 请求头携带 `.token` 调用 `/v1/admin/*`。
"""
from __future__ import annotations

import json
import os
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from atbrains_server import __version__
from atbrains_server.config import resolve_server_http_config
from atbrains_server.mcp import AtbrainsMCP
from atbrains_server.service import BadRequest, MemoryService
from atbrains_server.tokens import header_value

HERE = Path(__file__).resolve().parent
CONSOLE_HTML = HERE / "console" / "index.html"
_CONSOLE_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)


class _PayloadTooLarge(ValueError):
    pass


class _AtbrainsHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


def jdump(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")


class ConsoleTokenStore:
    """控制台访问口令管理器（线程安全 + 按 mtime 缓存，权限 600）。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._cache: Optional[tuple[int, str]] = None

    def get(self) -> str:
        with self._lock:
            try:
                st = self.path.stat()
            except OSError:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(secrets.token_urlsafe(24))
                os.replace(tmp, self.path)
                os.chmod(self.path, 0o600)
                st = self.path.stat()
            if self._cache is not None and self._cache[0] == st.st_mtime_ns:
                return self._cache[1]
            value = self.path.read_text(encoding="utf-8").strip()
            self._cache = (st.st_mtime_ns, value)
            return value


class ServerRuntime:
    """把 MemoryService / AtbrainsMCP / ConsoleToken / AccessLog 绑定到一起。"""

    def __init__(
        self,
        *,
        config_home: Optional[str] = None,
        data_dir: Optional[Path] = None,
        start_workers: bool = True,
        access_log: Optional[str] = None,
        service: Optional[MemoryService] = None,
    ) -> None:
        http_cfg = resolve_server_http_config(config_home)
        self.data_dir = Path(data_dir) if data_dir is not None else Path(http_cfg["data_dir"])
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.console_token = ConsoleTokenStore(self.data_dir / ".token")
        self.service = service or MemoryService(
            config_home=config_home,
            tokens_path=self.data_dir / "service-tokens.json",
            start_workers=start_workers,
            console_token_fn=self.console_token.get,
        )
        self.mcp = AtbrainsMCP(self.service)
        self.max_body_bytes = max(1024, int(self.service.base_cfg.get("max_body_bytes") or 33554432))
        self.socket_timeout = max(5.0, float(self.service.base_cfg.get("http_socket_timeout") or 30))
        self.access_log_path = access_log if access_log is not None else str(http_cfg["access_log"])
        self._log_lock = threading.Lock()
        self._log_fh = None

    def log_access(self, client_addr: str, fmt: str, args: tuple) -> None:
        if self.access_log_path == "-":
            return
        line = f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {client_addr} {fmt % args}\n"
        with self._log_lock:
            try:
                if self._log_fh is None:
                    p = Path(self.access_log_path)
                    p.parent.mkdir(parents=True, exist_ok=True)
                    self._log_fh = open(p, "a", encoding="utf-8", buffering=1)
                self._log_fh.write(line)
            except Exception:  # noqa: BLE001
                if self._log_fh is not None:
                    try:
                        self._log_fh.close()
                    except Exception:  # noqa: BLE001
                        pass
                self._log_fh = None

    def close(self) -> None:
        with self._log_lock:
            if self._log_fh is not None:
                try:
                    self._log_fh.close()
                except Exception:  # noqa: BLE001
                    pass
                self._log_fh = None
        eng = getattr(self.service, "_engine", None)
        if eng is not None and hasattr(eng, "close"):
            try:
                eng.close()
            except Exception:  # noqa: BLE001
                pass


def make_handler(runtime: ServerRuntime):
    """生成绑定指定 ServerRuntime 的 HTTP Handler 类（便于多实例单元测试）。"""

    class Handler(BaseHTTPRequestHandler):
        server_version = f"atbrains-server/{__version__}"
        protocol_version = "HTTP/1.1"
        timeout = runtime.socket_timeout

        def setup(self):
            super().setup()
            try:
                self.connection.settimeout(runtime.socket_timeout)
            except OSError:
                pass

        def log_message(self, fmt, *args):
            runtime.log_access(self.address_string(), fmt, args)

        def handle_one_request(self):
            try:
                super().handle_one_request()
            except (ConnectionResetError, BrokenPipeError, TimeoutError):
                self.close_connection = True

        def _send(
            self,
            code: int,
            body: bytes,
            ctype: str = "application/json; charset=utf-8",
            extra_headers: Optional[dict[str, str]] = None,
        ):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            if ctype.startswith("text/html"):
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Content-Security-Policy", _CONSOLE_CSP)
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if body:
                try:
                    self.wfile.write(body)
                except BrokenPipeError:
                    pass

        def _read_chunked_body(self) -> str:
            chunks: list[bytes] = []
            total = 0
            while True:
                line = self.rfile.readline(1024)
                if not line:
                    raise BadRequest("unexpected EOF in chunked body")
                size_str = line.split(b";", 1)[0].strip()
                try:
                    size = int(size_str, 16)
                except ValueError:
                    raise BadRequest("invalid chunk size") from None
                if size < 0:
                    raise BadRequest("negative chunk size")
                if size == 0:
                    # 读掉可选 trailer 直到空行
                    while True:
                        trailer = self.rfile.readline(4096)
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                total += size
                if total > runtime.max_body_bytes:
                    raise _PayloadTooLarge(f"request body exceeds {runtime.max_body_bytes} bytes")
                data = self.rfile.read(size)
                if len(data) != size:
                    raise BadRequest("truncated chunk payload")
                chunks.append(data)
                crlf = self.rfile.readline(4)
                if crlf not in (b"\r\n", b"\n"):
                    raise BadRequest("malformed chunk terminator")
            return b"".join(chunks).decode("utf-8", "replace")

        def _read_raw_body(self) -> str:
            te = str(self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in te:
                return self._read_chunked_body()
            raw_len = self.headers.get("Content-Length")
            if raw_len is None or not str(raw_len).strip():
                return ""
            try:
                n = int(raw_len)
            except ValueError:
                raise BadRequest("invalid Content-Length") from None
            if n < 0:
                raise BadRequest("negative Content-Length")
            if n > runtime.max_body_bytes:
                raise _PayloadTooLarge(f"request body exceeds {runtime.max_body_bytes} bytes")
            if n == 0:
                return ""
            return self.rfile.read(n).decode("utf-8", "replace")

        def _body(self) -> dict:
            raw = self._read_raw_body()
            if not raw.strip():
                return {}
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise BadRequest(f"invalid json: {exc.msg}") from None
            if not isinstance(parsed, dict):
                raise BadRequest("json body must be an object")
            return parsed

        def _v1(self, method: str, query: dict, read_body: bool = False):
            headers = dict(self.headers.items())
            body: dict = {}
            if read_body:
                try:
                    body = self._body()
                except _PayloadTooLarge as exc:
                    return self._send(413, jdump({"ok": False, "error": str(exc)}))
                except BadRequest as exc:
                    return self._send(400, jdump({"ok": False, "error": str(exc)}))
            flat = {k: v[0] for k, v in query.items()}
            code, payload = runtime.service.handle(
                method,
                urlparse(self.path).path,
                flat,
                body,
                headers,
                remote_ip=self.address_string(),
            )
            extra = {"WWW-Authenticate": 'Bearer realm="atbrains"'} if code == 401 else None
            return self._send(code, jdump(payload), extra_headers=extra)

        def _mcp(self):
            headers = dict(self.headers.items())
            ident = runtime.service.authorize_identity(headers, channel="mcp")
            if ident is None:
                return self._send(
                    401,
                    jdump({
                        "jsonrpc": "2.0", "id": None,
                        "error": {"code": -32001, "message": "unauthorized"},
                    }),
                    extra_headers={"WWW-Authenticate": 'Bearer realm="atbrains"'},
                )
            runtime.service.record_activity(
                ident,
                channel="mcp",
                headers=headers,
                path="/mcp",
                remote_ip=self.address_string(),
            )
            try:
                raw = self._read_raw_body()
                payload = json.loads(raw) if raw.strip() else None
            except _PayloadTooLarge as exc:
                return self._send(413, jdump({
                    "jsonrpc": "2.0", "id": None,
                    "error": {"code": -32600, "message": str(exc)},
                }))
            except Exception:  # noqa: BLE001
                return self._send(400, jdump({
                    "jsonrpc": "2.0", "id": None,
                    "error": {"code": -32700, "message": "parse error"},
                }))
            incoming_sid = header_value(headers, "Mcp-Session-Id").strip()
            code, obj, extra = runtime.mcp.handle(ident, payload, session_id=incoming_sid or None)
            body = b"" if obj is None else jdump(obj)
            return self._send(code, body, extra_headers=extra)

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            path = u.path
            if path == "/mcp":
                return self._send(405, jdump({
                    "jsonrpc": "2.0", "id": None,
                    "error": {"code": -32000, "message": "use POST /mcp (streamable HTTP, JSON response)"},
                }))
            if path.startswith("/v1/"):
                return self._v1("GET", q, read_body=False)
            if path in ("/", "/index.html"):
                if not CONSOLE_HTML.exists():
                    return self._send(404, b"index.html missing", "text/plain")
                return self._send(200, CONSOLE_HTML.read_bytes(), "text/html; charset=utf-8")
            return self._send(404, jdump({"error": "not found"}))

        def do_POST(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/mcp":
                return self._mcp()
            if u.path.startswith("/v1/"):
                return self._v1("POST", q, read_body=True)
            return self._send(404, jdump({"error": "not found"}))

        def do_PUT(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path.startswith("/v1/"):
                return self._v1("PUT", q, read_body=True)
            return self._send(404, jdump({"error": "not found"}))

        def do_PATCH(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path.startswith("/v1/"):
                return self._v1("PATCH", q, read_body=True)
            return self._send(404, jdump({"error": "not found"}))

        def do_DELETE(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/mcp":
                headers = dict(self.headers.items())
                if runtime.service.authorize_identity(headers, channel="mcp") is None:
                    return self._send(
                        401,
                        jdump({
                            "jsonrpc": "2.0", "id": None,
                            "error": {"code": -32001, "message": "unauthorized"},
                        }),
                        extra_headers={"WWW-Authenticate": 'Bearer realm="atbrains"'},
                    )
                return self._send(200, b"", "text/plain")
            if u.path.startswith("/v1/"):
                return self._v1("DELETE", q, read_body=True)
            return self._send(404, jdump({"error": "not found"}))

    return Handler


def create_http_server(
    host: str = "0.0.0.0",
    port: int = 8787,
    *,
    config_home: Optional[str] = None,
    data_dir: Optional[Path] = None,
    start_workers: bool = True,
    access_log: Optional[str] = None,
) -> tuple[ThreadingHTTPServer, ServerRuntime]:
    runtime = ServerRuntime(
        config_home=config_home,
        data_dir=data_dir,
        start_workers=start_workers,
        access_log=access_log,
    )
    runtime.console_token.get()
    runtime.service.tokens.load()
    server = _AtbrainsHTTPServer((host, int(port)), make_handler(runtime))
    return server, runtime


def main() -> None:
    cfg = resolve_server_http_config()
    host, port = cfg["host"], int(cfg["port"])
    server, runtime = create_http_server(host, port, start_workers=True)
    if getattr(runtime.service.engine, "_auto_migrate", True):
        runtime.service.engine.ensure_schema()
    print(f"atbrains-server v{__version__} → http://{host}:{port}/", flush=True)
    print(f"atbrains /v1 API      → http://{host}:{port}/v1/health", flush=True)
    print(f"atbrains /mcp         → http://{host}:{port}/mcp", flush=True)
    print(f"控制台口令文件         {runtime.console_token.path} (权限 600)", flush=True)
    if os.environ.get("ATBRAINS_PRINT_CONSOLE_TOKEN", "1").strip().lower() not in ("0", "false", "no", "off"):
        print(f"控制台 Token (:{port})  {runtime.console_token.get()}", flush=True)
    print(f"服务令牌表             {runtime.service.tokens.path} ({len(runtime.service.tokens.load())} 个身份, 权限 600)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        runtime.close()


if __name__ == "__main__":
    main()
