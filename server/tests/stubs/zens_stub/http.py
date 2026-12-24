"""桩内部的请求、响应与错误形状(与传输无关:进程内调用与 HTTP 服务共用)。

错误体沿用主程序错误形状 `{"error":{"code","message","details"?}}`,一个码只对应一个 HTTP 状态
(03 §1.4、§18);`details` 没有内容时整个键省略。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

# 03 §18 与沿用码:码 → HTTP 状态。桩只在这张表里取状态,避免同一码出现两个状态。
STATUS_OF: dict[str, int] = {
    "bad_request": 400,
    "redirect_uri_mismatch": 400,
    "oauth_invalid_grant": 400,
    "oauth_unsupported_grant_type": 400,
    "oauth_invalid_scope": 400,
    "unauthorized": 401,
    "pairing_code_invalid": 401,
    "oauth_invalid_client": 401,
    "permission_denied": 403,
    "extension_forbidden": 403,
    "extension_disabled": 403,
    "tenant_suspended": 403,
    "not_found": 404,
    "extension_not_found": 404,
    "object_type_not_found": 404,
    "extension_key_taken": 409,
    "secret_key_not_configured": 409,
    "manifest_invalid": 422,
    "scope_not_allowed": 422,
    "protocol_incompatible": 422,
    "callback_unreachable": 422,
    "validation_failed": 422,
    "too_many_requests": 429,
    "internal_error": 500,
    "service_unavailable": 503,
}


@dataclass
class Request:
    method: str
    path: str
    query: dict[str, str] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)  # 名字一律小写
    body: bytes = b""
    client_ip: str = "127.0.0.1"

    @classmethod
    def build(
        cls,
        method: str,
        target: str,
        headers: dict[str, str] | None = None,
        body: Any = None,
        client_ip: str = "127.0.0.1",
    ) -> Request:
        parts = urlsplit(target)
        query = {k: v[-1] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
        raw = body if isinstance(body, bytes) else b"" if body is None else _dumps(body)
        lower = {k.lower(): v for k, v in (headers or {}).items()}
        return cls(method.upper(), parts.path, query, lower, raw, client_ip)

    def header(self, name: str) -> str:
        return self.headers.get(name.lower(), "")


@dataclass
class Response:
    status: int
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)
    # 故障注入:HTTP 层先睡这么久再回应;hang = True 时睡完直接断开、不回应(超时类故障)。
    delay: float = 0.0
    hang: bool = False

    def raw(self) -> bytes:
        return b"" if self.body is None else _dumps(self.body)


class StubError(Exception):
    """处理器里抛出即按主程序错误形状回应。"""

    def __init__(
        self,
        code: str,
        message: str,
        details: Any = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.details = details
        self.headers = headers or {}

    def response(self) -> Response:
        body: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details is not None:
            body["details"] = self.details
        return Response(STATUS_OF[self.code], {"error": body}, dict(self.headers))


def _dumps(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def json_body(request: Request, required: bool = True) -> Any:
    """解析 JSON 请求体;不是 JSON 或含重复键 → 400 bad_request。"""
    if not request.body:
        if required:
            raise StubError("bad_request", "请求体不能为空")
        return None

    def no_dup(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"重复的键 {k}")
            out[k] = v
        return out

    try:
        return json.loads(request.body.decode("utf-8"), object_pairs_hook=no_dup)
    except (UnicodeDecodeError, ValueError) as exc:
        raise StubError("bad_request", "请求体不是合法 JSON") from exc


def json_object(request: Request, allowed: set[str] | None = None) -> dict[str, Any]:
    body = json_body(request)
    if not isinstance(body, dict):
        raise StubError("bad_request", "请求体须是 JSON 对象")
    if allowed is not None:
        unknown = sorted(set(body) - allowed)
        if unknown:
            raise StubError("bad_request", f"不认识的字段:{', '.join(unknown)}")
    return body


def as_dict(value: Any) -> dict[str, Any]:
    """对方报文里「应当是对象」的值:不是对象就当空对象(形状错误由调用方另行判定)。"""
    return value if isinstance(value, dict) else {}


def as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def int_param(query: dict[str, str], name: str, default: int, low: int, high: int) -> int:
    text = query.get(name)
    if text is None or text == "":
        return default
    try:
        value = int(text)
    except ValueError as exc:
        raise StubError("bad_request", f"{name} 须是整数") from exc
    if value < low or value > high:
        raise StubError("bad_request", f"{name} 须在 {low}–{high} 之间")
    return value
