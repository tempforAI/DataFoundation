"""认证夹具:《06》§5.3 的五种认证各一套校验与 OAuth 换令牌端点(`06:C-20`)。

凭证在构造时现生成(17 §2.6 金丝雀的做法),不写死在仓库里;用例从 `Credentials` 读。
OAuth 令牌带过期时间(按注入时钟),`revoke_tokens()` 让已发令牌立即失效,用来测「遇 401 刷新一次」。
"""

from __future__ import annotations

import base64
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from tests.fixtures.httpkit import Request, Response, error, json_response
from tests.support.clock import Clock

API_KEY_HEADER = "X-Api-Key"
API_KEY_QUERY = "api_key"
BASIC_USER = "df-fixture"
AUTH_KINDS = ("none", "api_key_header", "api_key_query", "bearer", "basic", "oauth2")


@dataclass
class Credentials:
    api_key: str = field(default_factory=lambda: "ak-" + secrets.token_hex(12))
    bearer: str = field(default_factory=lambda: "bt-" + secrets.token_hex(16))
    basic_password: str = field(default_factory=lambda: secrets.token_urlsafe(12))
    client_id: str = field(default_factory=lambda: "cid-" + secrets.token_hex(6))
    client_secret: str = field(default_factory=lambda: secrets.token_urlsafe(18))


class TokenIssuer:
    """OAuth2 客户端凭据(RFC 6749 §4.4)与「应用键 + 应用密钥换令牌」两种换法,共用一个令牌表。"""

    def __init__(self, creds: Credentials, clock: Clock, ttl_seconds: int = 3600) -> None:
        self.creds = creds
        self.clock = clock
        self.ttl_seconds = ttl_seconds
        self.issued = 0
        self._tokens: dict[str, datetime] = {}
        self._lock = threading.Lock()

    def _issue(self) -> str:
        token = "at-" + secrets.token_hex(16)
        with self._lock:
            self._tokens[token] = self.clock.now() + timedelta(seconds=self.ttl_seconds)
            self.issued += 1
        return token

    def valid(self, token: str) -> bool:
        with self._lock:
            expiry = self._tokens.get(token)
        return expiry is not None and self.clock.now() < expiry

    def revoke_tokens(self) -> None:
        with self._lock:
            self._tokens.clear()

    def standard(self, request: Request) -> Response:
        """`POST /oauth/token`:表单 grant_type=client_credentials;客户端认证放表单或 Basic 头。"""
        if request.method != "POST":
            return error(405, "method_not_allowed", "只收 POST")
        form = request.form()
        cid, secret = form.get("client_id"), form.get("client_secret")
        basic = _basic(request)
        if basic is not None:
            cid, secret = basic
        if form.get("grant_type") != "client_credentials":
            return json_response({"error": "unsupported_grant_type"}, 400)
        if (cid, secret) != (self.creds.client_id, self.creds.client_secret):
            return json_response({"error": "invalid_client"}, 401)
        body = {
            "access_token": self._issue(),
            "token_type": "Bearer",
            "expires_in": self.ttl_seconds,
        }
        if form.get("scope"):
            body["scope"] = form["scope"]
        return json_response(body, headers={"Cache-Control": "no-store"})

    def app_key(self, request: Request) -> Response:
        """`GET /open/auth/token?appKey=&appSecret=`:国内常见的变体,令牌在 `$.data.accessToken`。"""
        q = request.query
        if (q.get("appKey"), q.get("appSecret")) != (
            self.creds.client_id,
            self.creds.client_secret,
        ):
            return json_response({"code": 40001, "msg": "appKey 或 appSecret 不正确", "data": None})
        data = {"accessToken": self._issue(), "expire": self.ttl_seconds}
        return json_response({"code": 0, "msg": "ok", "data": data})


def _basic(request: Request) -> tuple[str, str] | None:
    header = request.headers.get("authorization", "")
    if not header.startswith("Basic "):
        return None
    try:
        user, _, password = base64.b64decode(header[6:]).decode("utf-8").partition(":")
    except ValueError:
        return None
    return user, password


def bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    return header[7:] if header.startswith("Bearer ") else None


def check(kind: str, request: Request, creds: Credentials, issuer: TokenIssuer) -> Response | None:
    """通过返回 None,不通过返回 401 响应(带 WWW-Authenticate,便于看出期望的格式)。"""
    checks: dict[str, Callable[[], bool]] = {
        "none": lambda: True,
        "api_key_header": lambda: request.headers.get(API_KEY_HEADER.lower()) == creds.api_key,
        "api_key_query": lambda: request.query.get(API_KEY_QUERY) == creds.api_key,
        "bearer": lambda: bearer_token(request) == creds.bearer,
        "basic": lambda: _basic(request) == (BASIC_USER, creds.basic_password),
        "oauth2": lambda: issuer.valid(bearer_token(request) or ""),
    }
    if checks[kind]():
        return None
    challenge = {"basic": 'Basic realm="fixture"'}.get(kind, 'Bearer realm="fixture"')
    return error(
        401, "unauthorized", f"认证不通过({kind})", headers={"WWW-Authenticate": challenge}
    )
