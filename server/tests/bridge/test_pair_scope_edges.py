"""Current pairing scope and worker JWKS authorization without live services."""

from __future__ import annotations

from dataclasses import replace
from typing import cast
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from datafoundation.bridge.current_pair import current_pair_scope
from datafoundation.bridge.paired_auth import load_paired_auth
from datafoundation.bridge.paths import Endpoint
from datafoundation.bridge.runtime import BridgeRuntime
from datafoundation.bridge.tokens import Unauthorized
from datafoundation.config import Role, load_settings
from datafoundation.store import Database
from tests.bridge.test_bridge_edges import RecordingDb, paired_rows
from tests.bridge.test_pairing_runtime import paired_fixture
from tests.bridge.test_sso_flow import Setup, b64
from tests.support.env import base_env

pytestmark = [pytest.mark.asyncio, pytest.mark.security]


async def test_current_scope_denial_before_any_database_or_network() -> None:
    setup = Setup()
    settings, _, _ = paired_rows()
    paired = paired_fixture(setup, setup.client)
    db = RecordingDb(values=[True, False])
    runtime = BridgeRuntime(cast(Database, db), settings, FastAPI(), paired)
    needed = frozenset({"org.read"})
    try:
        # An unrecognised or removed scope cannot be granted by DB alone.
        limited = replace(paired, allowed=("openid",))
        assert not await current_pair_scope(cast(Database, db), limited, needed)
        assert not db.calls
        assert not await runtime._paired_scope_current(limited, needed)
        assert not db.calls
        stale = replace(
            paired, protocol=replace(paired.protocol, pairing_current=AsyncMock(return_value=False))
        )
        assert not await current_pair_scope(cast(Database, db), stale, needed)
        assert not db.calls
        assert await runtime._paired_scope_current(paired, needed)
        assert not await runtime._paired_scope_current(paired, needed)
        assert [x[3] for x in db.calls if x[0] == "fetchval"] == [["org.read"], ["org.read"]]
    finally:
        await runtime.aclose()


@pytest.mark.parametrize("revoked_after_io", [False, True])
async def test_worker_jwks_requires_current_pair_both_sides(revoked_after_io: bool) -> None:
    server, row, key = paired_rows()
    setup = Setup()
    row["scopes_allowed"] = ["openid", "org.read"]
    settings = load_settings(
        base_env(
            DF_PUBLIC_URL="https://df.test",
            DF_ZENS_URL="https://zens.test",
            DF_MASTER_KEY=server.master_key.reveal(),
        ),
        Role.WORKER,
    )
    db = RecordingDb(
        rows=[row, key],
        values=[True, False] if revoked_after_io else [False],
        epoch_settings=settings,
    )
    calls: list[str] = []
    kid = "zk_20261224_87654321"

    def peer(request: httpx.Request) -> httpx.Response:
        assert request.url.path == Endpoint.JWKS.value
        calls.append(request.url.path)
        return httpx.Response(
            200,
            json={
                "keys": [
                    {
                        "kid": kid,
                        "alg": "EdDSA",
                        "kty": "OKP",
                        "crv": "Ed25519",
                        "use": "sig",
                        "x": b64(setup.key.public_key().public_bytes_raw()),
                    }
                ]
            },
        )

    auth = await load_paired_auth(
        cast(Database, db),
        settings,
        required=frozenset({"org.read"}),
        transport=httpx.MockTransport(peer),
    )
    assert auth is not None
    try:
        n = len(db.calls)
        assert not await auth.current_scopes(frozenset({"records.write"}))
        assert len(db.calls) == n
        # This is an actual verifier key load, not a mocked authorization result.
        with pytest.raises(Unauthorized):
            await auth.verifier._cache.key(kid)
        assert calls == ([Endpoint.JWKS.value] if revoked_after_io else [])
        assert not any(x[0] == "execute" for x in db.calls)
        assert all(x[-1] == ["org.read"] for x in db.calls if x[0] == "fetchval")
    finally:
        await auth.aclose()
        await setup.client.aclose()
