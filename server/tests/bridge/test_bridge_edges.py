"""Boundary failures, repository parameter binding and paired SSO bootstrap."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest

from datafoundation.bridge.client import BridgeError, ZensClient
from datafoundation.bridge.paired_sso import PairedSsoError, load_paired_sso
from datafoundation.bridge.paths import AUTHORIZE_PAGE, Endpoint
from datafoundation.bridge.repository import LoginRepository
from datafoundation.bridge.sso import LoginError, LoginState
from datafoundation.bridge.tokens import JWKSCache, TokenVerifier, Unauthorized
from datafoundation.config import Role, Settings, load_settings
from datafoundation.store import Database, Tx
from datafoundation.store.key_epoch_db import DbKeyring, load_db_keyring
from datafoundation.store.sealing import CANARY_NAME, CANARY_PLAINTEXT, platform_aad, seal
from tests.support.env import base_env

pytestmark = pytest.mark.security


def legacy_epoch_rows(settings: Settings) -> list[dict[str, Any]]:
    observed = seal(settings.master_key, CANARY_PLAINTEXT, platform_aad(CANARY_NAME, 1), 1)
    return [
        {
            "phase": "legacy_unverified",
            "generation": 1,
            "active_kek_id": None,
            "other_kek_id": None,
            "canary_epoch": 1,
            "canary_version": 1,
            "canary_wrapped_dek": observed.wrapped_dek,
            "canary_dek_nonce": observed.dek_nonce,
            "canary_nonce": observed.nonce,
            "canary_ciphertext": observed.ciphertext,
        }
    ]


async def legacy_test_ring(settings: Settings) -> DbKeyring:
    return await load_db_keyring(
        cast(Tx, RecordingDb(epoch_settings=settings)), settings.master_key
    )


class RecordingDb:
    def __init__(
        self,
        rows: list[Any] | None = None,
        values: list[Any] | None = None,
        *,
        epoch_settings: Settings | None = None,
    ) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.rows = list(rows or [])
        self.values = list(values or [])
        self.epoch_rows = legacy_epoch_rows(epoch_settings) if epoch_settings is not None else []

    @asynccontextmanager
    async def platform(self) -> AsyncIterator[RecordingDb]:
        self.calls.append(("platform",))
        yield self

    @asynccontextmanager
    async def in_tenant(self, tenant: Any) -> AsyncIterator[RecordingDb]:
        self.calls.append(("tenant", tenant))
        yield self

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append(("execute", sql, *args))
        return "INSERT 0 1"

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.calls.append(("fetchrow", sql, *args))
        return self.rows.pop(0)

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        self.calls.append(("fetch", sql, *args))
        if "FROM df.key_epoch_state" in sql:
            return self.epoch_rows
        return []

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.calls.append(("fetchval", sql, *args))
        return self.values.pop(0)


@pytest.mark.asyncio
async def test_repository_binds_all_values_and_rejects_unmatched() -> None:
    tid, iid, uid, jti = (uuid4() for _ in range(4))
    now = datetime.now(UTC)
    state = LoginState("s" * 43, bytes(32), "v" * 43, "/app/", now + timedelta(minutes=9))
    fake = RecordingDb(
        rows=[
            None,
            {
                "state": state.state,
                "nonce_hash": state.nonce_hash,
                "code_verifier": state.verifier,
                "target_path": state.target,
                "expires_at": state.expires_at,
            },
        ],
        values=[False, True, None, uid, None, jti],
    )
    repo = LoginRepository(cast(Database, fake))
    txhash = bytes(32)
    await repo.save(txhash, state)
    assert fake.calls[-1][2:] == (
        txhash,
        state.state,
        state.nonce_hash,
        state.verifier,
        state.target,
        state.expires_at,
    )
    assert await repo.consume(txhash, "wrong") is None
    assert await repo.consume(txhash, state.state) == state
    assert not await repo.installation_exists(str(tid), str(iid))
    assert await repo.installation_exists(str(tid), str(iid))
    assert not await repo.create_session(
        tenant_id=str(tid), installation_id=str(iid), user_id=str(uid), cookie_hash=txhash
    )
    assert await repo.create_session(
        tenant_id=str(tid), installation_id=str(iid), user_id=str(uid), cookie_hash=txhash
    )
    assert fake.calls[-1][2:] == (tid, iid, uid, txhash)
    before = len(fake.calls)
    assert not await repo.claim_replay(str(tid), str(jti), "catalog", int(now.timestamp()))
    assert len(fake.calls) == before
    assert not await repo.claim_replay(str(tid), str(jti), "action", int(now.timestamp()))
    assert await repo.claim_replay(str(tid), str(jti), "cancel", int(now.timestamp()))
    assert fake.calls[-1][2:5] == (tid, jti, "cancel")


def paired_rows() -> tuple[Any, dict[str, Any], dict[str, Any]]:
    settings = load_settings(
        base_env(DF_PUBLIC_URL="https://df.test", DF_ZENS_URL="https://zens.test"), Role.SERVER
    )
    now = datetime.now(UTC)
    row = {
        "state": "paired",
        "scopes_allowed": ["openid"],
        "zens_url": "https://zens.test",
        "base_url": "https://df.test",
        "web_origin": "https://df.test",
        "issuer": "zens",
        "protocol_version": "1.0",
        "client_id": uuid4(),
        "paired_at": now,
        "updated_at": now,
        "endpoints": json.dumps(
            {
                "token": Endpoint.OAUTH_EXCHANGE.value,
                "jwks": Endpoint.JWKS.value,
                "userinfo": Endpoint.USERINFO.value,
                "authorize_page": AUTHORIZE_PAGE,
            }
        ),
        "manifest": json.dumps(
            {
                "key": "df",
                "base_url": "https://df.test",
                "web_origin": "https://df.test",
                "sso": {
                    "redirect_uris": ["https://df.test/sso/callback"],
                    "initiate_login_uri": "https://df.test/sso/initiate",
                },
            }
        ),
    }
    # Synthetic credential, sealed using the actual repository primitive.
    import secrets

    secret = "zcs_" + secrets.token_urlsafe(32)
    encrypted = seal(settings.master_key, secret.encode(), platform_aad("zens_client_secret", 1))
    key = {
        "version": 1,
        "updated_at": now,
        "kek_id": encrypted.kek_id,
        "wrapped_dek": encrypted.wrapped_dek,
        "dek_nonce": encrypted.dek_nonce,
        "nonce": encrypted.nonce,
        "ciphertext": encrypted.ciphertext,
    }
    return settings, row, key


@pytest.mark.asyncio
async def test_paired_loader_fail_closed_default_and_changed_version() -> None:
    settings, row, key = paired_rows()
    disabled_rows: list[dict[str, Any] | None] = [
        None,
        row | {"state": "disabled"},
        row | {"scopes_allowed": []},
    ]
    for disabled in disabled_rows:
        db = RecordingDb(rows=[disabled])
        assert await load_paired_sso(cast(Database, db), settings) is None
    db = RecordingDb(rows=[row, key], values=[True, True, False], epoch_settings=settings)

    def forbidden(_: httpx.Request) -> httpx.Response:
        raise AssertionError("SSO bootstrap must not contact upstream")

    paired = await load_paired_sso(
        cast(Database, db), settings, transport=httpx.MockTransport(forbidden)
    )
    assert paired is not None
    try:
        start = await paired.flow.begin("/app/")
        assert start.authorize_url.startswith("https://zens.test" + AUTHORIZE_PAGE)
        with pytest.raises(LoginError, match="pairing_changed"):
            await paired.flow.begin("/app/")
    finally:
        await paired.aclose()


@pytest.mark.parametrize(
    "mode",
    [
        "missing_key",
        "origin",
        "endpoint",
        "manifest",
        "wrong_aad",
        "bad_protocol",
        "bad_client",
        "bad_json",
    ],
)
@pytest.mark.asyncio
async def test_tampered_paired_bootstrap_is_rejected(mode: str) -> None:
    settings, row, key = paired_rows()
    if mode == "missing_key":
        second = None
    else:
        second = key
        changes = {
            "origin": {"zens_url": "https://attacker.test"},
            "endpoint": {"endpoints": json.dumps({"token": "https://attacker.test"})},
            "manifest": {"manifest": json.dumps({"key": "other", "sso": {}})},
            "bad_protocol": {"protocol_version": "2.0"},
            "bad_client": {"client_id": "not-a-uuid"},
            "bad_json": {"manifest": "[]"},
        }
        row.update(changes.get(mode, {}))
        if mode == "wrong_aad":
            key["version"] = 2
    with pytest.raises(PairedSsoError):
        await load_paired_sso(
            cast(Database, RecordingDb(rows=[row, second], epoch_settings=settings)), settings
        )


@pytest.mark.parametrize("header", ["Thu, 01 Jan 2026 00:01:00 GMT", "invalid"])
@pytest.mark.asyncio
async def test_retry_after_http_date_and_invalid_fallback(header: str) -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC).timestamp()
    clock = start
    calls = 0

    def respond(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": header})

    client = ZensClient(
        "https://zens.test",
        transport=httpx.MockTransport(respond),
        monotonic=lambda: clock,
        wall_clock=lambda: start,
    )
    try:
        with pytest.raises(BridgeError):
            await client.jwks()
        clock += 59
        with pytest.raises(BridgeError):
            await client.jwks()
        assert calls == 1
        clock += 1
        with pytest.raises(BridgeError):
            await client.jwks()
        assert calls == 2
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_http_client_requests_and_remote_errors_are_sanitized() -> None:
    replies = [
        httpx.Response(403, json={"error": {"code": "permission_denied", "message": "private"}}),
        httpx.Response(200, headers={"content-type": "text/plain"}, content=b"private"),
        httpx.Response(
            200,
            headers={"content-encoding": "gzip", "content-type": "application/json"},
            stream=httpx.ByteStream(b"not internal data"),
        ),
        httpx.Response(200, json=["private"]),
        httpx.Response(200, headers={"content-type": "application/json"}, content=b'{"x":NaN}'),
    ]
    client = ZensClient(
        "https://zens.test", transport=httpx.MockTransport(lambda _: replies.pop(0))
    )
    try:
        with pytest.raises(BridgeError, match="invalid_endpoint"):
            await client.request(cast(Endpoint, "/internal/private"))
        with pytest.raises(BridgeError, match="invalid_request"):
            await client.request(Endpoint.PAIR, data={"x": "1"}, body={"x": 2})
        with pytest.raises(BridgeError, match="invalid_recovery_probe"):
            await client.request(Endpoint.JWKS, recovery_probe=True)
        for _ in range(5):
            with pytest.raises(BridgeError) as error:
                await client.jwks()
            assert "private" not in str(error.value)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_jwks_malformed_documents_fail_closed() -> None:
    documents: list[dict[str, Any]] = [
        {},
        {"keys": []},
        {"keys": [{"kty": "RSA"}]},
        {
            "keys": [
                {"kty": "OKP", "crv": "Ed25519", "use": "sig", "alg": "EdDSA", "kid": "a", "x": "x"}
            ]
        },
    ]
    for doc in documents:

        async def fetch(value: dict[str, Any] = doc) -> dict[str, Any]:
            return value

        cache = JWKSCache(fetch)
        with pytest.raises(Unauthorized):
            await cache.key("a")

    async def failure() -> dict[str, Any]:
        raise OSError("private material")

    with pytest.raises(Unauthorized, match="unauthorized"):
        await JWKSCache(failure).key("a")
    with pytest.raises(ValueError):
        TokenVerifier(JWKSCache(failure), "bad", "sample")


@pytest.mark.asyncio
async def test_reject_malformed_jwt_before_network() -> None:
    async def fetch() -> dict[str, Any]:
        raise AssertionError("malformed token attempted network")

    async def install(_: str, __: str) -> bool:
        raise AssertionError("malformed token attempted install")

    verifier = TokenVerifier(JWKSCache(fetch), str(uuid4()), "sample")
    for token in ("x", "x.y.z", "e30.e30.A", "x" * 16385, "W10.e30.A"):
        with pytest.raises(Unauthorized):
            await verifier.callback("Bearer " + token, purpose="catalog", installation=install)
    with pytest.raises(Unauthorized):
        await verifier.callback("basic value", purpose="catalog", installation=install)
    with pytest.raises(Unauthorized):
        await verifier.identity("x", nonce="", installation=install)
