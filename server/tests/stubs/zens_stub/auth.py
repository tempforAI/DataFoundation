"""鉴权与限流:客户端凭证(`ExtClient`)、扩展令牌的判定步骤(03 §2.4)、按对象的滑动窗口限流(03 §2.7)。

限流按单进程计数(主程序多实例各自计数是已知局限,03 §2.7;桩 README「已知差异」)。
时间一律取桩的注入时钟,便于用例推进时间验证 `Retry-After`(16:SEP-5.3)。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import math
import re
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from tests.stubs.zens_stub import tokens
from tests.stubs.zens_stub.http import Request, StubError
from tests.stubs.zens_stub.state import Client, Installation, Member, Tenant

if TYPE_CHECKING:
    from tests.stubs.zens_stub.app import ZensStub

CLOCK_SKEW = 60  # 03 §2.2 规则 2
WINDOW = timedelta(minutes=1)
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


class RateLimiter:
    """滑动窗口:每个(桶名, 对象)一个时间戳队列。"""

    def __init__(self) -> None:
        self._hits: dict[tuple[str, str], deque[datetime]] = {}

    def check(self, bucket: str, subject: str, limit: int, now: datetime) -> None:
        """超额 → 429 too_many_requests + Retry-After(秒,向上取整,至少 1)。"""
        hits = self._hits.setdefault((bucket, subject), deque())
        while hits and now - hits[0] >= WINDOW:
            hits.popleft()
        if len(hits) >= limit:
            wait = max(1, math.ceil((hits[0] + WINDOW - now).total_seconds()))
            raise StubError(
                "too_many_requests", "请求太频繁,请稍后再试", headers={"Retry-After": str(wait)}
            )
        hits.append(now)

    def note(self, bucket: str, subject: str, now: datetime) -> None:
        """只记一次(用于「只数认证失败」的桶)。"""
        self._hits.setdefault((bucket, subject), deque()).append(now)

    def reset(self) -> None:
        self._hits.clear()


# ---------------------------------------------------------------- 客户端凭证(03 §2.5 ExtClient)

INVALID_CLIENT_HEADERS = {"WWW-Authenticate": 'Basic realm="zens"'}


def ext_client(stub: ZensStub, request: Request) -> Client:
    """`Authorization: Basic base64(client_id:client_secret)`;失败一律 401 oauth_invalid_client。"""
    now = stub.now()
    auth = request.header("authorization")
    client: Client | None = None
    if auth.startswith("Basic "):
        try:
            raw = base64.b64decode(auth[6:], validate=True).decode("utf-8")
            client_id, secret = raw.split(":", 1)
        except (ValueError, UnicodeDecodeError):
            client_id, secret = "", ""
        client = stub.clients.get(client_id)
        if client is not None and not _secret_ok(client, secret, now):
            client = None
    if client is None or client.status in ("pairing", "revoked"):
        # 只数认证失败的请求:每 IP 每分钟 20 次(03 §2.7)。超出后同样 429。
        stub.limiter.check("ext_client_fail", request.client_ip, 20, now)
        raise StubError("oauth_invalid_client", "客户端凭证无效", headers=INVALID_CLIENT_HEADERS)
    return client


def _secret_ok(client: Client, secret: str, now: datetime) -> bool:
    given = digest(secret)
    if client.secret_hash and hmac.compare_digest(given, client.secret_hash):
        return True
    return bool(
        client.prev_secret_hash
        and client.prev_secret_expires
        and now < client.prev_secret_expires
        and hmac.compare_digest(given, client.prev_secret_hash)
    )


# ---------------------------------------------------------------- 扩展令牌(03 §2.4)


@dataclass
class ExtSession:
    tenant: Tenant
    user: Member
    installation: Installation
    client: Client
    token_type: str  # sa | user
    scopes: list[str]
    claims: dict[str, Any]


def _uuid(value: Any) -> bool:
    return isinstance(value, str) and bool(UUID_RE.match(value))


def _step1(stub: ZensStub, token: str) -> tuple[dict[str, Any], dict[str, Any]]:
    now = stub.now()
    try:
        header, claims = tokens.verify(token, stub.keyring, now)
    except (ValueError, KeyError, TypeError) as exc:
        raise StubError("unauthorized", "令牌无效") from exc
    aud = claims.get("aud")
    ts_ok = isinstance(claims.get("exp"), int) and isinstance(claims.get("iat"), int)
    stamp = int(now.timestamp())
    checks = (
        claims.get("iss") == tokens.ISSUER,
        isinstance(aud, list) and "zens-api" in aud,
        header.get("typ") in ("zens-sa+jwt", "zens-user+jwt"),
        ts_ok and claims["exp"] >= stamp - CLOCK_SKEW and claims["iat"] <= stamp + CLOCK_SKEW,
        all(_uuid(claims.get(k)) for k in ("sub", "tid", "iid", "cid")),
    )
    if not all(checks):
        raise StubError("unauthorized", "令牌无效")
    return header, claims


def bearer_alg(request: Request) -> str | None:
    """Bearer 令牌 JOSE 头里的 `alg`;没带令牌或拆不开返回 None。"""
    auth = request.header("authorization")
    if not auth.startswith("Bearer "):
        return None
    try:
        header, _, _, _ = tokens.decode_unverified(auth[7:])
    except (ValueError, TypeError):
        return None
    return str(header.get("alg"))


def extension(stub: ZensStub, request: Request, scope: str) -> ExtSession:
    """`Extension(scope)` 路由的判定(03 §2.4 第 1–8 步;第 9 步授权与套餐桩不实现)。"""
    session = identify(stub, request)
    if scope not in session.scopes:
        raise StubError("permission_denied", "令牌范围不足", {"missing": f"scope:{scope}"})
    stub.limiter.check("installation", session.installation.id, 600, stub.now())
    return session


def identify(stub: ZensStub, request: Request) -> ExtSession:
    """第 1–5 步:验令牌、对上用户与安装、安装与租户可用。"""
    auth = request.header("authorization")
    if not auth.startswith("Bearer "):
        raise StubError("unauthorized", "缺少令牌")
    if bearer_alg(request) == "HS256":
        # 用户登录令牌调 Extension 路由:这类路由对登录用户等于不存在(03 §2.4 末条)
        raise StubError("not_found", "接口不存在")
    header, claims = _step1(stub, auth[7:])
    tenant = stub.tenants.get(claims["tid"])
    user = tenant.members.get(claims["sub"]) if tenant else None
    inst = stub.installations.get(claims["iid"])
    client = stub.clients.get(claims["cid"])
    typ = header["typ"]
    if (
        tenant is None
        or user is None
        or inst is None
        or client is None
        or inst.tenant_id != tenant.id
        or inst.client_id != client.id
        or user.status != "active"
        or (typ == "zens-sa+jwt" and (user.kind != "service" or inst.service_account_id != user.id))
        or (typ == "zens-user+jwt" and user.kind != "member")
    ):
        raise StubError("unauthorized", "令牌对应的用户或安装不存在")
    if typ == "zens-user+jwt" and user.password_changed_at is not None:
        if claims["iat"] < int(user.password_changed_at.timestamp()):
            raise StubError("unauthorized", "令牌早于最近一次改密")
    if inst.status != "active" or client.status != "active":
        raise StubError("extension_disabled", "扩展已停用")
    if tenant.status != "active":
        raise StubError("tenant_suspended", "租户已停用")
    granted = set(inst.granted_scopes)
    effective = [s for s in str(claims.get("scope", "")).split() if s in granted]
    kind = "sa" if typ == "zens-sa+jwt" else "user"
    return ExtSession(tenant, user, inst, client, kind, effective, claims)


def new_id() -> str:
    return str(uuid.uuid4())
