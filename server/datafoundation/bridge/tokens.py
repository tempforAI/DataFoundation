"""Independent Ed25519 signature and endpoint binding checks (03 §2.2, §13.1).

The caller must supply the authoritative installation lookup and, for state-changing callbacks,
an atomic persistent replay claim. This module is not a session or route implementation.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from datafoundation.clock import SYSTEM_CLOCK


class Unauthorized(Exception):
    """Never expose token contents in error messages."""

    def __init__(self) -> None:
        super().__init__("unauthorized")


def _b64(value: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise Unauthorized()
    try:
        raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        raise Unauthorized() from None
    if base64.urlsafe_b64encode(raw).decode().rstrip("=") != value:
        raise Unauthorized()
    return raw


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise Unauthorized()
        result[key] = value
    return result


def _reject_constant(_: str) -> None:
    raise Unauthorized()


def _object(raw: bytes) -> dict[str, Any]:
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_pairs,
            parse_constant=_reject_constant,
        )
    except (UnicodeError, ValueError, RecursionError):
        raise Unauthorized() from None
    if not isinstance(value, dict):
        raise Unauthorized()
    return value


def _uuid(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


class JWKSCache:
    """One-hour TTL; unknown-kid refreshes globally throttled per instance."""

    def __init__(
        self,
        fetch: Callable[[], Awaitable[dict[str, Any]]],
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fetch = fetch
        self._now = monotonic
        self._keys: dict[str, Ed25519PublicKey] = {}
        self._expires = float("-inf")
        self._last_attempt = float("-inf")
        self._lock = asyncio.Lock()

    def prime(self, document: dict[str, Any], ttl: float) -> None:
        """Seed before first use without extending the authoritative freshness interval."""
        if self._keys or not 0 < ttl <= 3600:
            raise Unauthorized()
        self._keys = self._parse(document)
        self._expires = self._now() + ttl

    async def key(self, kid: str) -> Ed25519PublicKey:
        async with self._lock:
            now = self._now()
            if now < self._expires and kid in self._keys:
                return self._keys[kid]
            if now - self._last_attempt >= 60:
                self._last_attempt = now
                try:
                    document = await self._fetch()
                    keys = self._parse(document)
                except Exception:
                    raise Unauthorized() from None
                self._keys = keys
                self._expires = self._now() + 3600
            if self._now() >= self._expires or kid not in self._keys:
                raise Unauthorized()
            return self._keys[kid]

    @staticmethod
    def _parse(document: dict[str, Any]) -> dict[str, Ed25519PublicKey]:
        values = document.get("keys")
        if not isinstance(values, list) or len(values) > 128:
            raise Unauthorized()
        keys: dict[str, Ed25519PublicKey] = {}
        for value in values:
            if not isinstance(value, dict) or any(
                value.get(k) != v
                for k, v in {
                    "kty": "OKP",
                    "crv": "Ed25519",
                    "use": "sig",
                    "alg": "EdDSA",
                }.items()
            ):
                raise Unauthorized()
            kid, x = value.get("kid"), value.get("x")
            if not isinstance(kid, str) or not 0 < len(kid) <= 128 or kid in keys:
                raise Unauthorized()
            if not isinstance(x, str):
                raise Unauthorized()
            raw = _b64(x)
            if len(raw) != 32:
                raise Unauthorized()
            keys[kid] = Ed25519PublicKey.from_public_bytes(raw)
        return keys


def _wall_time() -> float:
    return SYSTEM_CLOCK.now().timestamp()


InstallationLookup = Callable[[str, str], Awaitable[bool]]
ReplayClaim = Callable[[str, str, str, int], Awaitable[bool]]


class TokenVerifier:
    def __init__(
        self,
        cache: JWKSCache,
        client_id: str,
        extension_key: str,
        *,
        now: Callable[[], float] = _wall_time,
    ) -> None:
        if not _uuid(client_id) or not extension_key:
            raise ValueError("invalid client identity")
        self._cache = cache
        self._client_id = client_id
        self._extension_key = extension_key
        self._now = now

    async def _verify(self, token: str, typ: str, *, lifetime: int = 120) -> dict[str, Any]:
        if len(token) > 16384:
            raise Unauthorized()
        parts = token.split(".")
        if len(parts) != 3:
            raise Unauthorized()
        header = _object(_b64(parts[0]))
        kid = header.get("kid")
        if (
            header.get("alg") != "EdDSA"
            or header.get("typ") != typ
            or set(header) != {"alg", "typ", "kid"}
            or not isinstance(kid, str)
            or not 0 < len(kid) <= 128
        ):
            raise Unauthorized()
        payload = _b64(parts[1])
        signature = _b64(parts[2])
        if len(signature) != 64:
            raise Unauthorized()
        key = await self._cache.key(kid)
        try:
            key.verify(signature, (parts[0] + "." + parts[1]).encode("ascii"))
        except InvalidSignature:
            raise Unauthorized() from None
        claims = _object(payload)
        audience = claims.get("aud")
        audiences = [audience] if isinstance(audience, str) else audience
        if (
            claims.get("iss") != "zens"
            or not isinstance(audiences, list)
            or not all(isinstance(a, str) for a in audiences)
            or claims.get("ext") != self._extension_key
        ):
            raise Unauthorized()
        if typ == "zens-sa+jwt":
            if audiences != ["zens-api"] or not isinstance(claims.get("scope"), str):
                raise Unauthorized()
        elif self._client_id not in audiences:
            raise Unauthorized()
        if typ == "JWT":
            if audience != self._client_id:
                raise Unauthorized()
        elif claims.get("cid") != self._client_id:
            raise Unauthorized()
        if typ == "zens-user+jwt" and (
            "zens-api" not in audiences or not isinstance(claims.get("scope"), str)
        ):
            raise Unauthorized()
        if not all(_uuid(claims.get(k)) for k in ("sub", "tid", "iid", "jti")):
            raise Unauthorized()
        iat, exp = claims.get("iat"), claims.get("exp")
        now = self._now()
        if (
            type(iat) is not int
            or type(exp) is not int
            or not 0 < exp - iat <= lifetime
            or exp <= now - 60
            or iat >= now + 60
        ):
            raise Unauthorized()
        return claims

    async def identity(
        self, token: str, *, nonce: str, installation: InstallationLookup
    ) -> dict[str, Any]:
        if not nonce:
            raise Unauthorized()
        return await self.identity_hashed(
            token, nonce_hash=hashlib.sha256(nonce.encode()).digest(), installation=installation
        )

    async def identity_hashed(
        self, token: str, *, nonce_hash: bytes, installation: InstallationLookup
    ) -> dict[str, Any]:
        claims = await self._verify(token, "JWT", lifetime=300)
        candidate = claims.get("nonce")
        if (
            not isinstance(candidate, str)
            or not candidate
            or not hmac.compare_digest(hashlib.sha256(candidate.encode()).digest(), nonce_hash)
            or type(claims.get("auth_time")) is not int
            or not isinstance(claims.get("name"), str)
            or not isinstance(claims.get("tenant_name"), str)
        ):
            raise Unauthorized()
        if not await installation(claims["tid"], claims["iid"]):
            raise Unauthorized()
        return claims

    async def sso_access(self, token: str, *, identity: dict[str, Any]) -> dict[str, Any]:
        claims = await self._verify(token, "zens-user+jwt", lifetime=300)
        if claims.get("pur") != "sso" or "openid" not in claims["scope"].split():
            raise Unauthorized()
        if any(claims[k] != identity.get(k) for k in ("sub", "tid", "iid", "ext")):
            raise Unauthorized()
        return claims

    async def service_account(
        self, token: str, *, tenant_id: str, installation_id: str, account_id: str
    ) -> dict[str, Any]:
        claims = await self._verify(token, "zens-sa+jwt", lifetime=600)
        if (claims["tid"], claims["iid"], claims["sub"]) != (
            tenant_id,
            installation_id,
            account_id,
        ):
            raise Unauthorized()
        return claims

    async def mcp_preflight(
        self, authorization: str, *, installation: InstallationLookup
    ) -> dict[str, Any]:
        """Authenticate before the MCP body is read; method binding follows parsing."""
        if not authorization.startswith("Bearer ") or len(authorization) > 16391:
            raise Unauthorized()
        token = authorization[7:]
        parts = token.split(".")
        if len(parts) != 3:
            raise Unauthorized()
        header = _object(_b64(parts[0]))
        typ = header.get("typ")
        if typ not in ("zens-call+jwt", "zens-user+jwt"):
            raise Unauthorized()
        claims = await self._verify(token, typ)
        if not await installation(claims["tid"], claims["iid"]):
            raise Unauthorized()
        if typ == "zens-call+jwt":
            if claims.get("pur") != "catalog":
                raise Unauthorized()
        elif (
            claims.get("pur") != "tool"
            or not _uuid(claims.get("trn"))
            or not isinstance(claims.get("tcl"), str)
        ):
            raise Unauthorized()
        return claims

    async def callback(
        self,
        authorization: str,
        *,
        purpose: str,
        installation: InstallationLookup,
        tool: str | None = None,
        ref: str | None = None,
        claim_replay: ReplayClaim | None = None,
    ) -> dict[str, Any]:
        typ = {
            "catalog": "zens-call+jwt",
            "tool": "zens-user+jwt",
            "action": "zens-user+jwt",
            "cancel": "zens-call+jwt",
        }.get(purpose)
        if typ is None or not authorization.startswith("Bearer "):
            raise Unauthorized()
        claims = await self._verify(authorization[7:], typ)
        if not await installation(claims["tid"], claims["iid"]):
            raise Unauthorized()
        if claims.get("pur") != purpose:
            raise Unauthorized()
        if purpose == "tool":
            if not tool or claims.get("tcl") != tool or not _uuid(claims.get("trn")):
                raise Unauthorized()
        elif purpose in {"action", "cancel"}:
            act = "execute" if purpose == "action" else "cancel"
            if not ref or claims.get("prv") != ref or claims.get("act") != act:
                raise Unauthorized()
        if purpose in {"action", "cancel"}:
            # Include clock tolerance in the storage expiry so accepted late tokens cannot replay.
            if claim_replay is None or not await claim_replay(
                claims["tid"], claims["jti"], purpose, claims["exp"] + 60
            ):
                raise Unauthorized()
        return claims
