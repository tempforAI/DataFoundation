"""OIDC authorization-code/PKCE flow (03 §13.7), with server-owned one-use state."""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol
from urllib.parse import SplitResult, urlencode, urlsplit

from datafoundation.bridge.client import ZensClient
from datafoundation.bridge.paths import AUTHORIZE_PAGE, Endpoint
from datafoundation.bridge.tokens import InstallationLookup, TokenVerifier, Unauthorized
from datafoundation.clock import SYSTEM_CLOCK


def _now() -> datetime:
    return SYSTEM_CLOCK.now()


def _hash(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _random() -> str:
    return secrets.token_urlsafe(32)


_RANDOM_FORMAT = re.compile(r"[A-Za-z0-9_-]{43}")
_SAFE_PATH = re.compile(r"/app/[A-Za-z0-9_~./-]*")


class LoginError(Exception):
    """Application-safe failure; never contains OAuth parameters or tokens."""


@dataclass(frozen=True)
class LoginState:
    state: str = field(repr=False)
    nonce_hash: bytes = field(repr=False)
    verifier: str = field(repr=False)
    target: str
    expires_at: datetime


class LoginStore(Protocol):
    async def save(self, transaction_hash: bytes, value: LoginState) -> None: ...
    async def consume(self, transaction_hash: bytes, state: str) -> LoginState | None:
        """Atomically delete and return only an unexpired matching state."""
        ...

    async def create_session(
        self, *, tenant_id: str, installation_id: str, user_id: str, cookie_hash: bytes
    ) -> bool:
        """Create only for an active installation/member in one transaction."""
        ...


@dataclass(frozen=True)
class LoginStart:
    transaction_cookie: str = field(repr=False)
    authorize_url: str = field(repr=False)


@dataclass(frozen=True)
class LoginComplete:
    session_cookie: str = field(repr=False)
    csrf_cookie: str = field(repr=False)
    target: str


def _origin(value: str, *, allow_http: bool) -> SplitResult:
    parsed = urlsplit(value)
    if (
        parsed.scheme not in ({"https", "http"} if allow_http else {"https"})
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("invalid configured origin")
    # Fail configuration early for out-of-range ports.
    _ = parsed.port
    return parsed


def _origin_key(parsed: SplitResult) -> tuple[str, str | None, int]:
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


def safe_target(target: str, public_origin: SplitResult) -> str:
    """Return a local /app path; reject URL parsing ambiguities and traversal."""
    if not target or len(target) > 2048 or any(ord(c) <= 32 or ord(c) == 127 for c in target):
        return "/app/"
    if "\\" in target or target.startswith("//"):
        return "/app/"
    try:
        parsed = urlsplit(target)
        if parsed.scheme or parsed.netloc:
            if (
                parsed.username is not None
                or parsed.password is not None
                or _origin_key(parsed) != _origin_key(public_origin)
            ):
                return "/app/"
        if parsed.fragment or not _SAFE_PATH.fullmatch(parsed.path):
            return "/app/"
        if any(part in {".", ".."} for part in parsed.path.split("/")):
            return "/app/"
        # Percent escapes in a query remain query data, not path. Reject controls and
        # escaped backslashes/line breaks to keep the Location header unambiguous.
        if re.search(r"%(?:0[0-9a-fA-F]|1[0-9a-fA-F]|7[fF]|5[cC])", parsed.query):
            return "/app/"
        return parsed.path + ("?" + parsed.query if parsed.query else "")
    except ValueError:
        return "/app/"


class SsoFlow:
    def __init__(
        self,
        *,
        client: ZensClient,
        verifier: TokenVerifier,
        store: LoginStore,
        installation: InstallationLookup,
        client_credentials: tuple[str, str],
        public_origin: str,
        authorization_origin: str,
        allow_http: bool = False,
        now: Callable[[], datetime] = _now,
        pairing_current: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        self._client = client
        self._verifier = verifier
        self._store = store
        self._installation = installation
        self._credentials = client_credentials
        self._public_origin = _origin(public_origin, allow_http=allow_http)
        auth_origin = _origin(authorization_origin, allow_http=allow_http)
        self._authorize = auth_origin.geturl().rstrip("/") + AUTHORIZE_PAGE
        self._redirect = self._public_origin.geturl().rstrip("/") + "/sso/callback"
        self._now = now
        self._pairing_current = pairing_current
        self.secure = self._public_origin.scheme == "https"

    async def _require_pairing(self) -> None:
        if self._pairing_current is not None and not await self._pairing_current():
            raise LoginError("pairing_changed")

    async def begin(
        self, target: str, *, issuer: str | None = None, client_id: str | None = None
    ) -> LoginStart:
        if (issuer is not None or client_id is not None) and (
            issuer != "zens" or client_id != self._credentials[0]
        ):
            raise LoginError("invalid_initiation")
        await self._require_pairing()
        transaction, state, nonce, verifier = (_random() for _ in range(4))
        target = safe_target(target, self._public_origin)
        await self._store.save(
            _hash(transaction),
            LoginState(state, _hash(nonce), verifier, target, self._now() + timedelta(minutes=10)),
        )
        challenge = base64.urlsafe_b64encode(_hash(verifier)).decode().rstrip("=")
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self._credentials[0],
                "redirect_uri": self._redirect,
                "scope": "openid",
                "state": state,
                "nonce": nonce,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        return LoginStart(transaction, self._authorize + "?" + query)

    async def complete(
        self,
        transaction_cookie: str,
        *,
        state: str,
        issuer: str,
        code: str | None,
        error: str | None = None,
    ) -> LoginComplete:
        if (
            issuer != "zens"
            or not _RANDOM_FORMAT.fullmatch(transaction_cookie)
            or not _RANDOM_FORMAT.fullmatch(state)
        ):
            raise LoginError("invalid_callback")
        await self._require_pairing()
        temporary = await self._store.consume(_hash(transaction_cookie), state)
        if temporary is None or self._now() >= temporary.expires_at:
            raise LoginError("invalid_callback")
        # A matched transaction is consumed even if the remote exchange fails.
        if error or not code or len(code) > 1024 or any(ord(c) < 33 for c in code):
            raise LoginError("authorization_failed")
        result = await self._client.request(
            Endpoint.OAUTH_EXCHANGE,
            basic=self._credentials,
            body={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._redirect,
                "code_verifier": temporary.verifier,
            },
        )
        identity, access = result.get("id_token"), result.get("access_token")
        if (
            not isinstance(identity, str)
            or not isinstance(access, str)
            or result.get("token_type") != "Bearer"
        ):
            raise LoginError("invalid_tokens")
        try:
            claims = await self._verifier.identity_hashed(
                identity, nonce_hash=temporary.nonce_hash, installation=self._installation
            )
            await self._verifier.sso_access(access, identity=claims)
        except Unauthorized:
            raise LoginError("invalid_tokens") from None
        await self._require_pairing()
        session, csrf = _random(), _random()
        if not await self._store.create_session(
            tenant_id=claims["tid"],
            installation_id=claims["iid"],
            user_id=claims["sub"],
            cookie_hash=_hash(session),
        ):
            raise LoginError("member_unavailable")
        return LoginComplete(session, csrf, safe_target(temporary.target, self._public_origin))
