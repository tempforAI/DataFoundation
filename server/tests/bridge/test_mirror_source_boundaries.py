"""Non-live mirror read orchestration with a signed in-memory synthetic peer.

Only store reads and the paired-auth loader are fixtures: the product
binding, guards, cache, EdDSA verifier, HTTP client and parser all run.
No real network, database, authorization expansion or cursor mutation.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import cast
from uuid import UUID, uuid4

import httpx
import pytest

from datafoundation.bridge import mirror_source
from datafoundation.bridge.client import BridgeError, ZensClient
from datafoundation.bridge.paired_auth import PairedAuth, PairedSsoError
from datafoundation.bridge.paths import Endpoint
from datafoundation.bridge.tokens import JWKSCache, TokenVerifier
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Settings, load_settings
from datafoundation.store import Database, StoreError
from tests.bridge.test_mirror_source import public_doc
from tests.bridge.test_sso_flow import Setup
from tests.support.env import base_env

_CURSOR = "synthetic+/?="
_STAMP = "2026-12-25T00:00:00Z"
_REQUIRED = frozenset({"ontology.read", "org.read", "records.read"})


class _Fixture:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
        self.mode = mode
        self.setup = Setup()
        self.setup.now = SYSTEM_CLOCK.now()
        self.tenant = UUID(self.setup.tenant)
        self.mirror = uuid4()
        self.calls: list[Endpoint] = []
        self.params: dict[str, str] = {}
        self.closed = False
        self.allowed = True
        self.row: dict[str, object] = {
            "installation_id": UUID(self.setup.install),
            "service_account_id": UUID(self.setup.account),
            "org_authz_version": 4,
            "timezone": "UTC",
            "object_key": "equipment",
            "ontology_seq": 0,
            "cursor": _CURSOR,
            "updated_at": self.setup.now,
            "dataset_id": uuid4(),
        }
        if mode == "initial":
            self.row["cursor"] = None
            self.row["ontology_seq"] = None
        elif mode == "unbound_cursor":
            self.row["ontology_seq"] = None
        elif mode == "invalid_cursor":
            self.row["cursor"] = "bad cursor"
        elif mode == "invalid_dataset":
            self.row["dataset_id"] = "not-a-uuid"
        self.transport = httpx.MockTransport(self.peer)
        self.client = ZensClient("https://zens.test", transport=self.transport)
        verifier = TokenVerifier(
            JWKSCache(self.client.jwks),
            self.setup.client_id,
            "sample",
            now=lambda: self.setup.now.timestamp(),
        )
        self.auth = PairedAuth(
            self.client,
            (self.setup.client_id, "synthetic-fixture"),
            tuple(sorted(_REQUIRED)),
            verifier,
            self.current,
        )
        original_close = self.auth.aclose

        async def close(_: PairedAuth) -> None:
            await original_close()
            self.closed = True
            if mode == "close_error":
                raise OSError("synthetic closing failure")

        monkeypatch.setattr(PairedAuth, "aclose", close)
        monkeypatch.setattr(mirror_source, "load_paired_auth", self.load)

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[_Fixture]:
        assert tenant == self.tenant
        yield self

    async def fetchrow(self, sql: str, tenant: UUID, mirror: UUID, scopes: list[str]) -> object:
        assert tenant == self.tenant and mirror == self.mirror
        assert "SELECT" in sql and sorted(_REQUIRED) == scopes
        if self.mode == "store_error":
            raise StoreError("synthetic unavailable")
        if self.mode == "missing":
            return None
        return dict(self.row)

    async def load(
        self,
        db: Database,
        settings: Settings,
        *,
        required: frozenset[str],
        transport: httpx.AsyncBaseTransport | None,
    ) -> PairedAuth | None:
        assert required == _REQUIRED and settings.role is Role.WORKER
        if self.mode == "unpaired":
            return None
        if self.mode == "pair_error":
            raise PairedSsoError()
        return self.auth

    async def current(self, required: frozenset[str]) -> bool:
        assert required == _REQUIRED
        return self.allowed

    def peer(self, req: httpx.Request) -> httpx.Response:
        assert req.url.host == "zens.test"
        endpoint = Endpoint(req.url.path)
        self.calls.append(endpoint)
        if endpoint is Endpoint.JWKS:
            return self.setup.response(req)
        if endpoint is Endpoint.OAUTH_EXCHANGE:
            scopes = _REQUIRED - {"records.read"} if self.mode == "signed_scope" else _REQUIRED
            claims = self.setup.base(600) | {
                "sub": self.setup.account,
                "aud": ["zens-api"],
                "cid": self.setup.client_id,
                "scope": " ".join(sorted(scopes)),
            }
            return httpx.Response(
                200,
                json={
                    "access_token": self.setup.sign("zens-sa+jwt", claims),
                    "token_type": "Bearer",
                    "expires_in": 600,
                    "installation_id": self.setup.install,
                    "service_account_id": self.setup.account,
                },
            )
        if endpoint is Endpoint.ORG_VERSION:
            version = 5 if self.mode == "org_changed" else 4
            return httpx.Response(200, json={"authz_version": version, "timezone": "UTC"})
        if endpoint is Endpoint.ONTOLOGY:
            doc = public_doc()
            if self.mode == "ontology_changed" and self.calls.count(Endpoint.ONTOLOGY) == 2:
                # Same unpublished seq, changed document: not a stable read.
                doc["doc"] = {
                    "format": 1,
                    "object_types": [
                        {
                            "key": "equipment",
                            "status": "active",
                            "visibility": "normal",
                            "properties": [{"key": "code", "type": "text"}],
                        }
                    ],
                }
            return httpx.Response(200, json=doc)
        assert endpoint is Endpoint.RECORD_CHANGES
        self.params = dict(req.url.params)
        if self.mode == "scope_revoked":
            self.allowed = False
        elif self.mode == "binding_changed":
            self.row["cursor"] = "new-runtime-cursor"
        elif self.mode == "transport_error":
            raise httpx.ConnectError("synthetic peer unavailable", request=req)
        return httpx.Response(
            200,
            json={
                "items": [],
                "next_cursor": _CURSOR if self.mode == "bad_page" else "next+/?=",
                "has_more": self.mode == "bad_page",
                "watermark": _STAMP,
            },
        )

    async def read(self, *, since: str | None = None) -> mirror_source.MirrorRead:
        worker = load_settings(base_env(DF_TIER="2"), Role.WORKER, phase=2)
        return await mirror_source.read_mirror_page(
            cast(Database, self),
            worker,
            self.tenant,
            self.mirror,
            since=since,
            limit=2,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["initial", "resume", "close_error"])
async def test_signed_read_observes_only_one_page(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    f = _Fixture(monkeypatch, mode)
    before = dict(f.row)
    read = await f.read(since=_STAMP if mode == "initial" else None)
    assert read.tenant == f.tenant and read.mirror == f.mirror
    assert read.page.next_cursor == "next+/?=" and read.page.items == ()
    assert read.previous_cursor == before["cursor"] and f.row == before and f.closed
    assert f.calls == [
        Endpoint.OAUTH_EXCHANGE,
        Endpoint.JWKS,
        Endpoint.ORG_VERSION,
        Endpoint.ONTOLOGY,
        Endpoint.RECORD_CHANGES,
        Endpoint.ONTOLOGY,
        Endpoint.ORG_VERSION,
    ]
    assert f.params == (
        {"object": "equipment", "limit": "2", "since": _STAMP}
        if mode == "initial"
        else {"object": "equipment", "limit": "2", "cursor": _CURSOR}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "code"),
    [
        ("missing", "permission_denied"),
        ("store_error", "zens_unavailable"),
        ("unbound_cursor", "invalid_request"),
        ("invalid_cursor", "invalid_response"),
        ("invalid_dataset", "permission_denied"),
        ("unpaired", "permission_denied"),
        ("pair_error", "permission_denied"),
    ],
)
async def test_invalid_local_binding_never_contacts_peer(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    code: str,
) -> None:
    f = _Fixture(monkeypatch, mode)
    try:
        with pytest.raises(BridgeError, match=code):
            await f.read()
        assert f.calls == []
    finally:
        await f.client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "code", "records"),
    [
        ("signed_scope", "permission_denied", 0),
        ("org_changed", "permission_denied", 0),
        ("scope_revoked", "permission_denied", 1),
        ("binding_changed", "permission_denied", 1),
        ("bad_page", "invalid_response", 1),
        ("ontology_changed", "mirror_ontology_changed", 1),
        ("transport_error", "transport_failure", 1),
    ],
)
async def test_read_failure_closes_and_never_fetches_another_page(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    code: str,
    records: int,
) -> None:
    f = _Fixture(monkeypatch, mode)
    with pytest.raises(BridgeError, match=code):
        await f.read()
    assert f.closed and f.calls.count(Endpoint.RECORD_CHANGES) == records


@pytest.mark.asyncio
async def test_since_cannot_replace_persisted_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    f = _Fixture(monkeypatch, "resume")
    try:
        with pytest.raises(BridgeError, match="invalid_request"):
            await f.read(since=_STAMP)
        with pytest.raises(BridgeError, match="invalid_request"):
            await f.read(since="bad")
        assert f.calls == []
    finally:
        await f.client.aclose()
