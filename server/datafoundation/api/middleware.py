"""请求上下文中间件(纯 ASGI,包在全部路由与异常处理之外)。

- **X-Request-ID**:每个请求生成新的 UUID,写进日志上下文与响应头;
  **请求头自带的 `X-Request-ID` 一律不采信**
  (12-01、02 §12、03 §13.1)——它只会被丢掉,不进日志、不进响应。所有响应(含 4xx、5xx、健康检查、
  静态文件、框架自己生成的 404)都经过这里,所以都带这个头。
- 主程序发来的 `ZenS-Request-ID`(UUID 形态才收)记进日志字段 `zens_request_id`(14 §8.2 关联)。
- 安全响应头(12 §1.14):全部响应 `X-Content-Type-Options: nosniff`;
  JSON 响应 `Cache-Control: no-store`。
- 路径或查询串含空字符 → 400 `bad_request`(12-22)。
- 未处理的异常 → 500 `internal_error`,异常只写日志(经脱敏过滤器),响应里没有任何内部信息。
- 每个请求一行访问日志 `http.request`:方法、**路由模板**(不记原始路径与查询串,`/sso/callback?code=…`
  不进日志,14 §8.2)、状态、耗时、响应字节、来源 IP(`DF_TRUST_PROXY=true` 才取 `X-Forwarded-For`)。
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any
from urllib.parse import unquote_to_bytes

from datafoundation.api.errors import ApiError, error_response, internal_error_response
from datafoundation.logs import bind_context

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

REQUEST_ID_HEADER = b"x-request-id"
_UUID = re.compile(r"^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
_QUIET_PATHS = ("/healthz", "/readyz")  # 健康检查只按调试级别记(14 §8.1「按采样记录」)

log = logging.getLogger("datafoundation.http")


def _has_nul(scope: Scope) -> bool:
    raw_path = scope.get("raw_path") or scope.get("path", "").encode()
    return b"\x00" in unquote_to_bytes(raw_path) or b"\x00" in unquote_to_bytes(
        scope.get("query_string", b"")
    )


def _client_ip(scope: Scope, trust_proxy: bool) -> str:
    if trust_proxy:
        for name, value in scope.get("headers", []):
            if name == b"x-forwarded-for":
                return str(value.decode("latin-1")).split(",")[0].strip()
    client = scope.get("client")
    return str(client[0]) if client else ""


def _header(scope: Scope, name: bytes) -> str:
    for key, value in scope.get("headers", []):
        if key == name:
            return str(value.decode("latin-1"))
    return ""


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp, *, trust_proxy: bool = False) -> None:
        self.app = app
        self.trust_proxy = trust_proxy

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = str(uuid.uuid4())
        zens_id = _header(scope, b"zens-request-id")
        scope.setdefault("state", {})["request_id"] = request_id
        started = time.monotonic()
        result = {"status": 0, "bytes": 0, "started": False}

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                result["status"] = message["status"]
                result["started"] = True
                message["headers"] = _decorate(
                    list(message.get("headers", [])),
                    request_id,
                    extension=str(scope.get("path", "")).startswith("/zens/v1/"),
                )
            elif message["type"] == "http.response.body":
                result["bytes"] = int(result["bytes"]) + len(message.get("body", b""))
            await send(message)

        with bind_context(
            request_id=request_id, zens_request_id=zens_id if _UUID.match(zens_id) else None
        ):
            try:
                if _has_nul(scope):
                    response = error_response(ApiError("bad_request", "路径或查询参数含空字符"))
                    await response(scope, receive, send_wrapper)
                else:
                    await self.app(scope, receive, send_wrapper)
            except Exception:
                log.exception("http.unhandled_error")
                if not result["started"]:
                    await internal_error_response()(scope, receive, send_wrapper)
            finally:
                self._log(scope, result, started)

    def _log(self, scope: Scope, result: dict[str, Any], started: float) -> None:
        route = scope.get("route")
        template = getattr(route, "path", None) or "(unmatched)"
        level = logging.DEBUG if scope.get("path") in _QUIET_PATHS else logging.INFO
        log.log(
            level,
            "http.request",
            extra={
                "method": scope.get("method", ""),
                "route": template,
                "status": result["status"],
                "duration_ms": round((time.monotonic() - started) * 1000, 1),
                "bytes": result["bytes"],
                "client_ip": _client_ip(scope, self.trust_proxy),
            },
        )


def _decorate(
    headers: list[tuple[bytes, bytes]], request_id: str, *, extension: bool = False
) -> list[tuple[bytes, bytes]]:
    # 去掉内层可能带出的同名头(包括任何回显请求头的实现),只留本系统生成的值。
    kept = [(k, v) for k, v in headers if k.lower() != REQUEST_ID_HEADER]
    if extension:
        kept = [
            (
                k,
                b"application/json; charset=utf-8"
                if k.lower() == b"content-type" and v.lower() == b"application/json"
                else v,
            )
            for k, v in kept
        ]
    kept.append((REQUEST_ID_HEADER, request_id.encode()))
    names = {k.lower() for k, _ in kept}
    if b"x-content-type-options" not in names:
        kept.append((b"x-content-type-options", b"nosniff"))
    content_type = next((v for k, v in kept if k.lower() == b"content-type"), b"")
    if content_type.startswith(b"application/json") and b"cache-control" not in names:
        kept.append((b"cache-control", b"no-store"))
    return kept
