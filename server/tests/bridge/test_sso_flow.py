"""SSO state, browser redirects, session tokens and per-installation retries."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI

from datafoundation.bridge.client import BridgeError, ZensClient
from datafoundation.bridge.paths import Endpoint
from datafoundation.bridge.service_tokens import ServiceTokenCache
from datafoundation.bridge.sso import LoginError, LoginState, SsoFlow
from datafoundation.bridge.sso_routes import create_sso_router
from datafoundation.bridge.tokens import JWKSCache, TokenVerifier, Unauthorized

pytestmark = pytest.mark.security


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


class MemoryStore:
    def __init__(self) -> None:
        self.states: dict[bytes, LoginState] = {}
        self.sessions: list[tuple[str, str, str, bytes]] = []

    async def save(self, transaction_hash: bytes, value: LoginState) -> None:
        self.states[transaction_hash] = value

    async def consume(self, transaction_hash: bytes, state: str) -> LoginState | None:
        value = self.states.get(transaction_hash)
        if value is None or value.state != state:
            return None
        return self.states.pop(transaction_hash)

    async def create_session(
        self, *, tenant_id: str, installation_id: str, user_id: str, cookie_hash: bytes
    ) -> bool:
        self.sessions.append((tenant_id, installation_id, user_id, cookie_hash))
        return True


class Setup:
    def __init__(self) -> None:
        self.now = datetime(2027, 1, 1, tzinfo=UTC)
        self.client_id, self.tenant, self.install, self.user, self.account = (
            str(uuid4()) for _ in range(5)
        )
        self.key = Ed25519PrivateKey.generate()
        self.store = MemoryStore()
        self.requests: list[httpx.Request] = []
        self.nonce = ""
        self.bad_identity = False
        self.fail_exchange = False
        self.disabled = False
        self.bad_access = False
        self.expected_verifier: str | None = None
        self.client = ZensClient(
            "https://zens.test",
            transport=httpx.MockTransport(self.response),
            monotonic=lambda: self.now.timestamp(),
            wall_clock=lambda: self.now.timestamp(),
        )
        self.verify = TokenVerifier(
            JWKSCache(self.client.jwks, monotonic=lambda: self.now.timestamp()),
            self.client_id,
            "sample",
            now=lambda: self.now.timestamp(),
        )
        self.flow = SsoFlow(
            client=self.client,
            verifier=self.verify,
            store=self.store,
            installation=self.installed,
            client_credentials=(self.client_id, "fake-test"),
            public_origin="https://df.test",
            authorization_origin="https://zens.test",
            now=lambda: self.now,
        )

    async def installed(self, tid: str, iid: str) -> bool:
        return (tid, iid) == (self.tenant, self.install)

    def sign(self, typ: str, claims: dict[str, Any]) -> str:
        prefix = b64(json.dumps({"alg": "EdDSA", "typ": typ, "kid": "a"}).encode())
        prefix += "." + b64(json.dumps(claims).encode())
        return prefix + "." + b64(self.key.sign(prefix.encode()))

    def base(self, lifetime: int) -> dict[str, Any]:
        return {
            "iss": "zens",
            "ext": "sample",
            "sub": self.user,
            "tid": self.tenant,
            "iid": self.install,
            "jti": str(uuid4()),
            "iat": int(self.now.timestamp()),
            "exp": int(self.now.timestamp()) + lifetime,
        }

    def response(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == Endpoint.JWKS.value:
            return httpx.Response(
                200,
                json={
                    "keys": [
                        {
                            "alg": "EdDSA",
                            "kid": "a",
                            "kty": "OKP",
                            "crv": "Ed25519",
                            "use": "sig",
                            "x": b64(self.key.public_key().public_bytes_raw()),
                        }
                    ]
                },
            )
        if self.disabled:
            return httpx.Response(
                403, json={"error": {"code": "extension_disabled", "message": "hidden"}}
            )
        if request.url.path != Endpoint.OAUTH_EXCHANGE.value:
            return httpx.Response(200, json={})
        body = json.loads(request.content)
        if self.fail_exchange:
            raise httpx.ConnectError("fake", request=request)
        if body["grant_type"] == "client_credentials":
            assert body["tenant_id"] == self.tenant
            token = self.sign(
                "zens-sa+jwt",
                self.base(600)
                | {
                    "sub": self.account,
                    "aud": ["zens-api"],
                    "cid": self.client_id,
                    "scope": "records.read",
                },
            )
            return httpx.Response(
                200,
                json={
                    "access_token": token,
                    "token_type": "Bearer",
                    "expires_in": 600,
                    "installation_id": self.install,
                    "service_account_id": self.account,
                },
            )
        assert body["grant_type"] == "authorization_code"
        assert body["redirect_uri"] == "https://df.test/sso/callback"
        assert body["code_verifier"] == self.expected_verifier
        identity = self.sign(
            "JWT",
            self.base(300)
            | {
                "aud": self.client_id,
                "name": "sample",
                "tenant_name": "sample",
                "auth_time": int(self.now.timestamp()),
                "nonce": "bad" if self.bad_identity else self.nonce,
            },
        )
        access = self.sign(
            "zens-user+jwt",
            self.base(300)
            | {
                "cid": self.client_id,
                "aud": ["zens-api", self.client_id],
                "scope": "openid",
                "pur": "sso",
                "sub": str(uuid4()) if self.bad_access else self.user,
            },
        )
        return httpx.Response(
            200,
            json={
                "id_token": identity,
                "access_token": access,
                "token_type": "Bearer",
                "expires_in": 300,
            },
        )

    def capture_start(self, location: str) -> str:
        query = parse_qs(urlsplit(location).query)
        self.nonce = query["nonce"][0]
        state = query["state"][0]
        temp = next(iter(self.store.states.values()))
        self.expected_verifier = temp.verifier
        assert query["code_challenge"][0] == b64(hashlib.sha256(temp.verifier.encode()).digest())
        assert query["code_challenge_method"] == ["S256"]
        assert temp.nonce_hash == hashlib.sha256(self.nonce.encode()).digest()
        assert len(state) == len(self.nonce) == len(temp.verifier) == 43
        return state


@pytest.mark.asyncio
async def test_sso_pkce_nonce_session_and_replay() -> None:
    setup = Setup()
    try:
        start = await setup.flow.begin("https://df.test/app/data?x=1")
        state = setup.capture_start(start.authorize_url)
        with pytest.raises(LoginError):
            await setup.flow.complete(
                start.transaction_cookie, state="z" * 43, issuer="zens", code="a"
            )
        assert not setup.requests
        complete = await setup.flow.complete(
            start.transaction_cookie, state=state, issuer="zens", code="a"
        )
        assert complete.target == "/app/data?x=1"
        assert setup.store.sessions == [
            (
                setup.tenant,
                setup.install,
                setup.user,
                hashlib.sha256(complete.session_cookie.encode()).digest(),
            )
        ]
        assert complete.session_cookie != complete.csrf_cookie
        with pytest.raises(LoginError):
            await setup.flow.complete(
                start.transaction_cookie, state=state, issuer="zens", code="a"
            )
    finally:
        await setup.client.aclose()


@pytest.mark.parametrize(
    "target",
    [
        "https://evil.test/app/home",
        "//evil.test/app/home",
        "/app/../admin",
        "/app/%2f%2fevil.test",
        "/app/\\evil.test",
        "/app/x?x=%0d%0aLocation:evil",
        "https://df.test.evil.test/app/home",
        "https://df.test@evil.test/app/home",
        "https://df.test:444/app/home",
        "/login",
        "/app/a#evil",
    ],
)
@pytest.mark.asyncio
async def test_malicious_redirect_falls_back(target: str) -> None:
    setup = Setup()
    try:
        await setup.flow.begin(target)
        assert next(iter(setup.store.states.values())).target == "/app/"
    finally:
        await setup.client.aclose()


@pytest.mark.parametrize("mode", ["nonce", "access", "transport", "expired", "remote_error"])
@pytest.mark.asyncio
async def test_failed_callbacks_never_create_session(mode: str) -> None:
    setup = Setup()
    try:
        start = await setup.flow.begin("/app/")
        state = setup.capture_start(start.authorize_url)
        setup.bad_identity = mode == "nonce"
        setup.bad_access = mode == "access"
        setup.fail_exchange = mode == "transport"
        if mode == "expired":
            setup.now += timedelta(minutes=10)
        with pytest.raises((LoginError, BridgeError)):
            await setup.flow.complete(
                start.transaction_cookie,
                state=state,
                issuer="zens",
                code="a",
                error="denied" if mode == "remote_error" else None,
            )
        with pytest.raises(LoginError):
            await setup.flow.complete(
                start.transaction_cookie, state=state, issuer="zens", code="a"
            )
        assert not setup.store.sessions
    finally:
        await setup.client.aclose()


@pytest.mark.asyncio
async def test_300s_sso_token_cannot_call_tool_or_catalog() -> None:
    setup = Setup()
    try:
        claims = setup.base(300) | {
            "cid": setup.client_id,
            "aud": ["zens-api", setup.client_id],
            "scope": "openid",
            "pur": "tool",
            "tcl": "lookup",
            "trn": str(uuid4()),
        }
        token = setup.sign("zens-user+jwt", claims)
        with pytest.raises(Unauthorized):
            await setup.verify.callback(
                "Bearer " + token, purpose="tool", tool="lookup", installation=setup.installed
            )
        with pytest.raises(Unauthorized):
            await setup.verify.sso_access(token, identity=claims)
    finally:
        await setup.client.aclose()


@pytest.mark.asyncio
async def test_service_token_cache_and_installation_pause() -> None:
    setup = Setup()
    cache = ServiceTokenCache(
        setup.client,
        setup.verify,
        (setup.client_id, "fake-test"),
        tenant_id=setup.tenant,
        installation_id=setup.install,
        account_id=setup.account,
        now=lambda: setup.now.timestamp(),
    )
    try:
        first = await cache.get()
        setup.now += timedelta(seconds=539)
        assert await cache.get() == first
        setup.now += timedelta(seconds=1)
        assert await cache.get() != first
        assert len([r for r in setup.requests if r.url.path == Endpoint.OAUTH_EXCHANGE.value]) == 2
        setup.disabled = True
        with pytest.raises(BridgeError):
            await setup.client.request(Endpoint.ORG_VERSION, bearer=first)
        count = len(setup.requests)
        with pytest.raises(BridgeError):
            await cache.get()
        with pytest.raises(BridgeError):
            await cache.get(recovery_probe=True)
        assert len(setup.requests) == count
        setup.now += timedelta(seconds=300)
        setup.disabled = False
        recovered = await cache.get(recovery_probe=True)
        assert recovered
        assert await cache.get() == recovered
    finally:
        await setup.client.aclose()


@pytest.mark.asyncio
async def test_router_headers_cookies_and_error_description_not_reflected() -> None:
    setup = Setup()
    app = FastAPI()
    app.include_router(create_sso_router(setup.flow))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as browser:
            start = await browser.get("/sso/login?target=/app/data")
            assert start.status_code == 302
            assert start.headers["content-security-policy"] == "frame-ancestors 'none'"
            assert "HttpOnly" in start.headers["set-cookie"]
            assert "Secure" in start.headers["set-cookie"]
            state = setup.capture_start(start.headers["location"])
            complete = await browser.get(
                "/sso/callback", params={"state": state, "iss": "zens", "code": "a"}
            )
            assert complete.status_code == 302 and complete.headers["location"] == "/app/data"
            cookies = complete.headers.get_list("set-cookie")
            assert any("__Host-df_session=" in c and "HttpOnly" in c for c in cookies)
            assert any("__Host-df_csrf=" in c and "HttpOnly" not in c for c in cookies)
            failure = await browser.get(
                "/sso/callback",
                params={
                    "state": state,
                    "iss": "zens",
                    "error": "denied",
                    "error_description": "<script>private</script>",
                },
            )
            assert failure.status_code == 400 and "private" not in failure.text
    finally:
        await setup.client.aclose()


@pytest.mark.asyncio
async def test_one_authorization_code_403_does_not_pause_other_logins() -> None:
    setup = Setup()
    try:
        first = await setup.flow.begin("/app/")
        state = setup.capture_start(first.authorize_url)
        setup.disabled = True
        with pytest.raises(BridgeError):
            await setup.flow.complete(
                first.transaction_cookie, state=state, issuer="zens", code="denied"
            )
        setup.disabled = False
        second = await setup.flow.begin("/app/")
        state = setup.capture_start(second.authorize_url)
        completed = await setup.flow.complete(
            second.transaction_cookie, state=state, issuer="zens", code="approved"
        )
        assert completed.target == "/app/"
    finally:
        await setup.client.aclose()
