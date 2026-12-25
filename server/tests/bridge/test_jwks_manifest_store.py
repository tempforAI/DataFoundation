"""Persistent JWKS and manifest replica safety at their independently testable boundaries."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from datafoundation.bridge.client import ZensClient
from datafoundation.bridge.jwks_store import PersistentJWKS
from datafoundation.bridge.manifest import SCOPES, manifest
from datafoundation.bridge.paired_auth import _unseal
from datafoundation.bridge.pairing import PairingError, sync_manifest
from datafoundation.bridge.tokens import JWKSCache, Unauthorized
from datafoundation.config import Settings
from datafoundation.store import Database
from tests.bridge.test_bridge_edges import legacy_test_ring, paired_rows
from tests.bridge.test_pairing_runtime import RecordingMeta

pytestmark = pytest.mark.security


class ReplicaDb(RecordingMeta):
    def __init__(
        self,
        rows: list[Any] | None = None,
        values: list[Any] | None = None,
        fetched: list[Any] | None = None,
        *,
        epoch_settings: Settings | None = None,
    ) -> None:
        super().__init__(rows, values, epoch_settings=epoch_settings)
        self.fetched = list(fetched or [])

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        if "FROM df.key_epoch_state" in sql:
            return await super().fetch(sql, *args)
        self.calls.append(("fetch", sql, *args))
        return self.fetched


@pytest.mark.asyncio
async def test_jwks_preload_freshness_and_authority_refresh() -> None:
    private = Ed25519PrivateKey.generate()
    public = base64.urlsafe_b64encode(private.public_key().public_bytes_raw()).decode().rstrip("=")
    kid = "zk_20261224_12345678"
    key = {"kid": kid, "kty": "OKP", "crv": "Ed25519", "alg": "EdDSA", "x": public, "use": "sig"}
    fetched = {"keys": [key]}
    upstream = 0

    def respond(_: httpx.Request) -> httpx.Response:
        nonlocal upstream
        upstream += 1
        return httpx.Response(200, json=fetched)

    client = ZensClient("https://zens.test", transport=httpx.MockTransport(respond))
    fake = ReplicaDb(values=[True, True, True], fetched=[key | {"remaining": 60}])
    replica = PersistentJWKS(cast(Database, fake), client, uuid4(), datetime.now(UTC))
    clock = 100.0
    cache = JWKSCache(replica.fetch, monotonic=lambda: clock)
    try:
        await replica.preload(cache)
        assert upstream == 0
        assert (await cache.key(kid)).public_bytes_raw() == private.public_key().public_bytes_raw()
        clock += 61
        await cache.key(kid)
        assert upstream == 1
        fetched["keys"] = []
        clock += 3601
        with pytest.raises(Unauthorized):
            await cache.key(kid)
        assert upstream == 2
        assert any(x[0] == "executemany" and x[2] == [(kid, public)] for x in fake.calls)
        assert any(x[0] == "execute" and "absent_since" in x[1] and x[-1] == [] for x in fake.calls)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_jwks_rejects_stale_pair_and_bad_authoritative_kid() -> None:
    private = Ed25519PrivateKey.generate()
    x = base64.urlsafe_b64encode(private.public_key().public_bytes_raw()).decode().rstrip("=")
    doc = {
        "keys": [
            {"kid": "bad", "x": x, "kty": "OKP", "crv": "Ed25519", "alg": "EdDSA", "use": "sig"}
        ]
    }
    calls = 0

    def respond(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=doc)

    client = ZensClient("https://zens.test", transport=httpx.MockTransport(respond))
    stale = PersistentJWKS(
        cast(Database, ReplicaDb(values=[False])), client, uuid4(), datetime.now(UTC)
    )
    try:
        with pytest.raises(Unauthorized):
            await stale.fetch()
        assert calls == 0
        current = PersistentJWKS(
            cast(Database, ReplicaDb(values=[True])), client, uuid4(), datetime.now(UTC)
        )
        with pytest.raises(Unauthorized):
            await current.fetch()
        assert calls == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_manifest_update_matches_config_and_not_remote_override() -> None:
    settings, _, stored = paired_rows()
    credential = _unseal(await legacy_test_ring(settings), stored)
    doc = manifest(settings)
    client_id = uuid4()
    row = {
        "state": "paired",
        "client_id": client_id,
        "zens_url": settings.zens_url,
        "base_url": doc["base_url"],
        "web_origin": doc["web_origin"],
        "manifest": doc | {"version": "old"},
    }
    response = {
        "protocol_version": "1.0",
        "status": "active",
        "scopes": {"requested": list(SCOPES), "allowed": list(SCOPES)},
        "manifest_warnings": [],
    }
    requests: list[dict[str, Any]] = []

    def respond(req: httpx.Request) -> httpx.Response:
        requests.append(json.loads(req.content))
        return httpx.Response(200, json=response)

    client = ZensClient(settings.zens_url, transport=httpx.MockTransport(respond))
    fake = ReplicaDb(
        rows=[
            row,
            stored,
            stored,
            row | {"manifest": doc},
            row | {"base_url": "https://bad.test"},
            row,
            stored,
        ],
        epoch_settings=settings,
    )
    try:
        assert await sync_manifest(
            cast(Database, fake), settings, client, (str(client_id), credential)
        )
        assert requests == [{"manifest": doc}]
        assert not await sync_manifest(
            cast(Database, fake), settings, client, (str(client_id), credential)
        )
        with pytest.raises(PairingError):
            await sync_manifest(
                cast(Database, fake), settings, client, (str(client_id), credential)
            )
        response["protocol_version"] = "2.0"
        with pytest.raises(PairingError):
            await sync_manifest(
                cast(Database, fake), settings, client, (str(client_id), credential)
            )
        assert len(requests) == 2
    finally:
        await client.aclose()
