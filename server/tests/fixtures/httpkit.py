"""夹具服务共用的最小 HTTP 外壳(17 §5.5:接口模拟服务、认证与分页夹具、客户系统写回桩)。

夹具本体是纯函数式的 `handle(Request) -> Response`:单元测试直接调(单元层禁网,17 §2.3),
live 用例与后续包的集成用例用 `FixtureServer` 挂到 127.0.0.1 的真监听上。
只绑本机回环:夹具里有「下一页指向别的主机」「响应体超大」一类故意的坏行为,不该被外面访问到。
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlsplit

LOOPBACK = "127.0.0.1"
MAX_REQUEST = 4 * 1024 * 1024


@dataclass
class Request:
    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]  # 名字一律小写
    body: bytes = b""
    base: str = "http://fixture.local"  # 按 Host 头还原的「协议 + 主机 + 端口」,拼下一页地址用

    @classmethod
    def build(
        cls,
        method: str,
        target: str,
        headers: dict[str, str] | None = None,
        body: bytes | dict[str, Any] | list[Any] | None = None,
        base: str = "http://fixture.local",
    ) -> Request:
        parts = urlsplit(target)
        raw = (
            body if isinstance(body, bytes) else b"" if body is None else json.dumps(body).encode()
        )
        return cls(
            method=method.upper(),
            path=parts.path or "/",
            query=dict(parse_qsl(parts.query, keep_blank_values=True)),
            headers={k.lower(): v for k, v in (headers or {}).items()},
            body=raw,
            base=base,
        )

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8")) if self.body else None

    def form(self) -> dict[str, str]:
        return dict(parse_qsl(self.body.decode("utf-8"), keep_blank_values=True))


@dataclass
class Response:
    status: int = 200
    body: bytes = b""
    content_type: str | None = "application/json; charset=utf-8"
    headers: dict[str, str] = field(default_factory=dict)
    delay: float = 0.0  # 先睡这么久再回应(慢接口、15 秒才成功)
    hang: float = 0.0  # 睡这么久后断开、不回应(无响应、写端点超时)

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


def json_response(doc: Any, status: int = 200, **kw: Any) -> Response:
    return Response(status, json.dumps(doc, ensure_ascii=False).encode("utf-8"), **kw)


def error(status: int, code: str, message: str, **kw: Any) -> Response:
    return json_response({"error": {"code": code, "message": message}}, status, **kw)


class App(Protocol):
    def handle(self, request: Request) -> Response: ...


@dataclass
class LogEntry:
    """请求序列里的一条:用例据此断言「取全且不多取」「客户系统只被调用一次」等(不记凭证原文)。"""

    seq: int
    method: str
    path: str
    query: dict[str, str]
    status: int
    auth_scheme: str | None


class RequestLog:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.entries: list[LogEntry] = []

    def add(self, request: Request, status: int) -> None:
        auth = request.headers.get("authorization")
        with self._lock:
            self.entries.append(
                LogEntry(
                    len(self.entries) + 1,
                    request.method,
                    request.path,
                    dict(request.query),
                    status,
                    auth.split(" ", 1)[0] if auth else None,
                )
            )

    def paths(self, prefix: str = "") -> list[str]:
        return [e.path for e in self.entries if e.path.startswith(prefix)]

    def clear(self) -> None:
        with self._lock:
            self.entries.clear()


class FixtureServer:
    """把一个夹具挂到 127.0.0.1 的随机端口;`close()` 同时放掉还在睡的「无响应」请求。"""

    def __init__(self, app: App, port: int = 0) -> None:
        self.app = app
        self.released = threading.Event()
        self.httpd = ThreadingHTTPServer((LOOPBACK, port), _handler(app, self.released))
        self.httpd.daemon_threads = True
        threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
        ).start()

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host!s}:{port}"

    def close(self) -> None:
        self.released.set()
        self.httpd.shutdown()
        self.httpd.server_close()

    def __enter__(self) -> FixtureServer:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _handler(app: App, released: threading.Event) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "df-fixture"

        def _serve(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_REQUEST:
                self.send_error(413)
                return
            body = self.rfile.read(length) if length else b""
            host = self.headers.get("Host") or LOOPBACK  # HTTP/1.1 客户端总会带 Host
            request = Request.build(self.command, self.path, dict(self.headers.items()), body)
            request.base = f"http://{host}"
            self._write(app.handle(request))

        def _write(self, response: Response) -> None:
            if response.delay:
                time.sleep(response.delay)
            if response.hang:
                released.wait(response.hang)  # 不回应,睡完(或夹具关闭)就断开
                self.close_connection = True
                return
            self.send_response(response.status)
            if response.content_type:
                self.send_header("Content-Type", response.content_type)
            for name, value in response.headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(response.body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(response.body)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _serve

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 覆盖基类签名
            return  # 请求序列记在夹具自己的 RequestLog 里

    return Handler


Route = Callable[[Request, dict[str, str]], Response]


def match(pattern: str, path: str) -> dict[str, str] | None:
    """`/orders/{id}` 式路径匹配;不匹配返回 None。"""
    want, got = pattern.strip("/").split("/"), path.strip("/").split("/")
    if len(want) != len(got):
        return None
    params: dict[str, str] = {}
    for w, g in zip(want, got, strict=True):
        if w.startswith("{") and w.endswith("}"):
            params[w[1:-1]] = g
        elif w != g:
            return None
    return params
