import asyncio
import json
from collections.abc import Awaitable, Callable
from uuid import UUID, uuid4

import httpx
import pytest

from datafoundation.bridge.client import BridgeError, ZensClient
from datafoundation.bridge.master_sync_sender import MasterRecordClient
from datafoundation.bridge.paths import Endpoint, record_upsert_path
from datafoundation.bridge.service_tokens import ServiceTokenCache
from tests.bridge.test_sso_flow import Setup


class Wire:
    def __init__(self) -> None:
        self.s = Setup()
        self.scope = "records.write ontology.read"
        self.clock = [0.0]
        self.calls: list[httpx.URL] = []
        self.mode = 200
        self.client = ZensClient(
            "https://zens.test",
            transport=httpx.MockTransport(self.respond),
            monotonic=lambda: self.clock[0],
        )

    def bind(
        self,
        *,
        tenant: UUID | None = None,
        guard: Callable[[], Awaitable[None]] | None = None,
    ) -> MasterRecordClient:
        s = self.s
        return MasterRecordClient(
            self.client,
            ServiceTokenCache(
                self.client,
                s.verify,
                (s.client_id, "synthetic"),
                tenant_id=s.tenant,
                installation_id=s.install,
                account_id=s.account,
                now=lambda: s.now.timestamp(),
            ),
            s.verify,
            tenant=tenant or UUID(s.tenant),
            installation=UUID(s.install),
            account=UUID(s.account),
            guard=guard,
        )

    def respond(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request.url)
        s = self.s
        if request.url.path == Endpoint.OAUTH_EXCHANGE.value:
            token = s.sign(
                "zens-sa+jwt",
                s.base(600)
                | {
                    "sub": s.account,
                    "aud": ["zens-api"],
                    "cid": s.client_id,
                    "scope": self.scope,
                },
            )
            return httpx.Response(
                200,
                json={
                    "access_token": token,
                    "token_type": "Bearer",
                    "expires_in": 600,
                    "installation_id": s.install,
                    "service_account_id": s.account,
                },
            )
        if request.url.path == Endpoint.ONTOLOGY.value:
            return httpx.Response(200, json={"seq": 1, "doc": {"format": 1, "object_types": []}})
        assert request.url.host == "zens.test" and request.url.query == b""
        assert request.headers["ZenS-Protocol-Version"] == "1.0"
        assert "X-Request-ID" not in request.headers
        assert request.headers["Authorization"].startswith("Bearer ")
        body = json.loads(request.content)
        assert body["match"] == "$identity" and len(body["items"]) == 1
        if self.mode == 302:
            return httpx.Response(302, headers={"Location": "https://attacker.test/"})
        if self.mode == 429:
            return httpx.Response(429, headers={"Retry-After": "30"})
        return httpx.Response(
            200,
            json={
                "summary": {"created": 1, "updated": 0, "unchanged": 0, "failed": 0},
                "results": [{"index": 0, "status": "created", "id": str(uuid4()), "version": 1}],
            },
        )


@pytest.mark.asyncio
async def test_path_origin_scope_and_retry() -> None:
    w = Wire()
    api = w.bind()
    try:
        for bad in (
            "../foo",
            "https://attacker.test",
            "foo%2fbar",
            "foo?x=1",
            "foo#x",
            "a__b",
            "a_",
            "sys_x",
            "A",
            "",
        ):
            with pytest.raises(BridgeError):
                await api.upsert(bad, "$identity", ({"code": "x"},))
        assert not w.calls
        await api.ontology()
        await api.upsert("item_a", "$identity", ({"code": "x"},))
        assert (
            str(w.calls[-1]) == "https://zens.test/api/v1/open/object-types/item_a/records/upsert"
        )
        w.mode = 302
        with pytest.raises(BridgeError):
            await api.upsert("item_a", "$identity", ({"code": "x"},))
        assert all(x.host == "zens.test" for x in w.calls)
        w.mode = 429
        with pytest.raises(BridgeError) as caught:
            await api.upsert("item_a", "$identity", ({"code": "x"},))
        assert caught.value.retry_after == 30
        before = len(w.calls)
        w.mode = 200
        with pytest.raises(BridgeError):
            await api.upsert("another_object", "$identity", ({"code": "x"},))
        w.clock[0] = 29
        with pytest.raises(BridgeError):
            await api.upsert("another_object", "$identity", ({"code": "x"},))
        assert len(w.calls) == before
        w.clock[0] = 30
        await api.upsert("another_object", "$identity", ({"code": "x"},))
        w.scope = "records.read"
        wrong = w.bind()
        before = len(w.calls)
        with pytest.raises(BridgeError, match="permission_denied"):
            await wrong.upsert("item_a", "$identity", ({"code": "x"},))
        assert len(w.calls) == before + 1 and w.calls[-1].path == Endpoint.OAUTH_EXCHANGE.value
        w.scope = "records.write"
        with pytest.raises(BridgeError, match="permission_denied"):
            await w.bind(tenant=uuid4()).upsert("item_a", "$identity", ({"code": "x"},))
    finally:
        await w.client.aclose()
        await w.s.client.aclose()


@pytest.mark.asyncio
async def test_direct_client_rejects_dynamic_shape() -> None:
    w = Wire()
    try:
        assert record_upsert_path("a_1b").endswith("/a_1b/records/upsert")
        for body in (
            {},
            {"match": "bad/path", "items": [{"data": {}}], "dry_run": False},
            {"match": "$identity", "items": [], "dry_run": False},
            {"match": "$identity", "items": [{"data": {"x": "a" * 1048576}}], "dry_run": False},
        ):
            with pytest.raises(BridgeError):
                await w.client.request(
                    Endpoint.RECORD_UPSERT, bearer="fake", object_key="item", body=body
                )
        with pytest.raises(BridgeError):
            await w.client.request(Endpoint.RECORD_UPSERT, bearer="fake", body={})
        with pytest.raises(BridgeError):
            await w.client.request(Endpoint.ORG_VERSION, bearer="fake", object_key="item")
        assert not w.calls
    finally:
        await w.client.aclose()
        await w.s.client.aclose()


@pytest.mark.asyncio
async def test_runtime_master_target_rechecks_binding_after_factory() -> None:
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager
    from typing import cast

    from fastapi import FastAPI

    from datafoundation.bridge.runtime import BridgeRuntime, _TenantClient
    from datafoundation.config import Role, load_settings
    from datafoundation.store import Database, Tx
    from datafoundation.tenancy.provision import Installation
    from tests.bridge.test_pairing_runtime import paired_fixture
    from tests.support.env import base_env
    from tests.support.source_epoch import legacy_epoch_rows

    wire = Wire()
    s = wire.s
    tenant = UUID(s.tenant)

    class Gate:
        active = True
        global_allowed = True

        @asynccontextmanager
        async def platform(self) -> AsyncIterator[Tx]:
            yield cast(Tx, self)

        @asynccontextmanager
        async def in_tenant(self, actual: UUID) -> AsyncIterator[Tx]:
            assert actual == tenant
            yield cast(Tx, self)

        async def fetch(self, sql: str, *args: object) -> list[dict[str, object]]:
            assert "FROM df.key_epoch_state" in sql
            return legacy_epoch_rows(settings.master_key)

        async def fetchval(self, sql: str, *args: object) -> bool:
            if "FROM df.zens_link" in sql:
                assert args == (UUID(s.client_id), ["ontology.read", "records.write"])
                return self.global_allowed
            assert "records.write" in sql and args == (tenant, UUID(s.install), UUID(s.account))
            return self.active

    settings = load_settings(base_env(), Role.SERVER)
    gate = Gate()
    runtime = BridgeRuntime(cast(Database, gate), settings, FastAPI(), None)
    try:
        with pytest.raises(BridgeError):
            await runtime.master_target(tenant)
        runtime.paired = paired_fixture(s, s.client)
        with pytest.raises(BridgeError):
            await runtime.master_target(tenant)
        install = Installation(
            UUID(s.install), UUID(s.account), scopes=("ontology.read", "records.write")
        )
        runtime._tenants[tenant] = _TenantClient(
            install,
            wire.client,
            ServiceTokenCache(
                wire.client,
                s.verify,
                (s.client_id, "synthetic"),
                tenant_id=s.tenant,
                installation_id=s.install,
                account_id=s.account,
                now=lambda: s.now.timestamp(),
            ),
        )
        target = await runtime.master_target(tenant)
        assert (await target.ontology())["seq"] == 1
        await target.upsert("item", "$identity", ({"code": "x"},))
        before = len(wire.calls)
        gate.active = False
        with pytest.raises(BridgeError, match="permission_denied"):
            await target.upsert("item", "$identity", ({"code": "x"},))
        assert len(wire.calls) == before
        gate.active = True
        gate.global_allowed = False
        with pytest.raises(BridgeError, match="permission_denied"):
            await target.ontology()
        assert len(wire.calls) == before
        gate.global_allowed = True
        runtime._tenants.pop(tenant)
        with pytest.raises(BridgeError, match="permission_denied"):
            await target.upsert("item", "$identity", ({"code": "x"},))
    finally:
        # The synthetic cache entry was removed; close its client explicitly.
        await wire.client.aclose()
        await runtime.aclose()


@pytest.mark.asyncio
async def test_invalid_write_response_is_not_confirmed_success() -> None:
    w = Wire()
    original = w.respond

    def invalid(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/records/upsert"):
            w.calls.append(req.url)
            return httpx.Response(200, json={"summary": {}, "results": []})
        return original(req)

    # A separate explicit mock peer; no real external dispatch.
    await w.client.aclose()
    w.client = ZensClient("https://zens.test", transport=httpx.MockTransport(invalid))
    try:
        with pytest.raises(BridgeError, match="master_write_outcome_unknown"):
            await w.bind().upsert("item", "$identity", ({"code": "x"},))
        assert sum(x.path.endswith("/records/upsert") for x in w.calls) == 1
    finally:
        await w.client.aclose()
        await w.s.client.aclose()


@pytest.mark.asyncio
async def test_master_cache_guard_rechecked_after_lock_wait() -> None:
    w = Wire()
    allowed = True
    entered = asyncio.Event()

    async def guard() -> None:
        entered.set()
        if not allowed:
            raise BridgeError("permission_denied", 403)

    target = w.bind(guard=guard)
    try:
        # The first guard runs before waiting for the shared SA cache lock.
        # The actual cached token/refresh can't bypass the guard inside it.
        async with target._credentials._lock:
            task = asyncio.create_task(target.ontology())
            await entered.wait()
            allowed = False
        with pytest.raises(BridgeError, match="permission_denied"):
            await task
        assert not w.calls
        allowed = True
        assert (await target.ontology())["seq"] == 1
        before = len(w.calls)
        entered.clear()
        async with target._credentials._lock:
            task = asyncio.create_task(target.upsert("item", "$identity", ({"code": "cached"},)))
            await entered.wait()
            allowed = False
        with pytest.raises(BridgeError, match="permission_denied"):
            await task
        assert len(w.calls) == before
    finally:
        await w.client.aclose()
        await w.s.client.aclose()
