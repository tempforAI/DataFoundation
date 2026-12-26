"""Non-live checks for durable SQL bindings, consistent polling, and lifecycle dispatch."""

from __future__ import annotations

import asyncio
import copy
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI

from datafoundation.bridge import pairing, runtime
from datafoundation.bridge.client import BridgeError, ZensClient
from datafoundation.bridge.manifest import SCOPES
from datafoundation.bridge.org_snapshot import fetch_snapshot, publish_snapshot
from datafoundation.bridge.paired_sso import PairedSso
from datafoundation.bridge.paths import Endpoint
from datafoundation.bridge.protocol import ProtocolContext
from datafoundation.bridge.service_tokens import ServiceTokenCache
from datafoundation.config import Role, load_settings
from datafoundation.store import Database
from datafoundation.tenancy.provision import Installation, ProvisionResult
from tests.bridge.test_bridge_edges import RecordingDb
from tests.bridge.test_pairing_org import org_page, pair_result
from tests.bridge.test_sso_flow import Setup
from tests.support.env import base_env


class RecordingMeta(RecordingDb):
    async def executemany(self, sql: str, args: Any) -> None:
        self.calls.append(("executemany", sql, args))


class CachedToken:
    async def get(self) -> str:
        return "synthetic"


@pytest.mark.asyncio
async def test_pairing_lock_and_sealed_sql_bindings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = load_settings(base_env(DF_PAIRING_CODE="zp1_" + "a" * 32), Role.SERVER)
    result = pair_result()
    calls = []

    def respond(_: httpx.Request) -> httpx.Response:
        calls.append("pair")
        return httpx.Response(201, json=result)

    async def provision(db: Database, tenant: UUID, install: Installation) -> ProvisionResult:
        return ProvisionResult(tenant, True)

    monkeypatch.setattr(pairing, "provision_tenant", provision)
    client = ZensClient(settings.zens_url, transport=httpx.MockTransport(respond))
    try:
        assert not await pairing.pair_once(
            cast(Database, RecordingMeta(values=[False])), settings, client
        )
        assert not await pairing.pair_once(
            cast(Database, RecordingMeta(values=[True, "paired"])), settings, client
        )
        fake = RecordingMeta(values=[True, None, 1], epoch_settings=settings)
        assert await pairing.pair_once(cast(Database, fake), settings, client)
        assert len(calls) == 1
        assert len([x for x in fake.calls if x[0] == "execute"]) == 3
        assert all(result["client_secret"] not in str(x) for x in fake.calls)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_snapshot_restart_and_transaction_bindings() -> None:
    a = org_page()
    a["members"]["total"] = 2
    a["members"]["limit"] = 1
    b = copy.deepcopy(a)
    b["authz_version"] = 5
    b["members"]["offset"] = 1
    c = copy.deepcopy(a)
    c["authz_version"] = 5
    d = copy.deepcopy(b)
    d["members"]["items"][0]["id"] = str(uuid4())
    pages = [a, b, c, d]

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == Endpoint.ORG_SNAPSHOT.value
        return httpx.Response(200, json=pages.pop(0))

    client = ZensClient("https://zens.test", transport=httpx.MockTransport(respond))
    try:
        s = await fetch_snapshot(client, cast(ServiceTokenCache, CachedToken()))
    finally:
        await client.aclose()
    assert s.version == 5 and len(s.members) == 2
    tenant, iid = uuid4(), uuid4()
    valid = {
        "status": "active",
        "installation_status": "active",
        "installation_id": iid,
        "authz_version": 4,
        "generated_at": s.generated_at,
    }
    fake = RecordingMeta(rows=[valid, None, valid | {"authz_version": 6}])
    assert await publish_snapshot(cast(Database, fake), tenant, iid, s)
    assert not await publish_snapshot(cast(Database, fake), tenant, iid, s)
    assert not await publish_snapshot(cast(Database, fake), tenant, iid, s)
    assert len([x for x in fake.calls if x[0] == "executemany"]) == 4
    assert all(x[1] == tenant for x in fake.calls if x[0] == "tenant")


async def _true() -> bool:
    return True


async def _replay(tid: str, jti: str, purpose: str, exp: int) -> bool:
    return True


def paired_fixture(setup: Setup, bootstrap: ZensClient) -> PairedSso:
    return PairedSso(
        setup.flow,
        bootstrap,
        (setup.client_id, "synthetic"),
        tuple(SCOPES),
        ProtocolContext(setup.verify, setup.installed, _replay, _true),
    )


@pytest.mark.asyncio
async def test_runtime_paired_discovery_refresh_and_suspend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = Setup()
    setup.now = datetime.now(UTC)
    settings = load_settings(base_env(), Role.SERVER)
    raw = pair_result()["installations"][0]
    raw.update(
        tenant_id=setup.tenant, installation_id=setup.install, service_account_id=setup.account
    )

    def bootstrap_response(request: httpx.Request) -> httpx.Response:
        assert request.url.path == Endpoint.INSTALLATIONS.value
        return httpx.Response(200, json={"items": [raw], "total": 1})

    bootstrap = ZensClient(settings.zens_url, transport=httpx.MockTransport(bootstrap_response))
    paired = paired_fixture(setup, bootstrap)
    fake = RecordingMeta(rows=[None, None, {"status": "active", "suspended_reason": ""}])
    events: list[tuple[str, str | int]] = []

    async def provision(db: Database, tenant: UUID, install: Installation) -> ProvisionResult:
        events.append(("provision", install.status))
        return ProvisionResult(tenant, True)

    async def suspend(db: Database, tenant: UUID, reason: str, clock: Any) -> int:
        events.append(("suspend", reason))
        return 1

    async def publish(db: Database, tenant: UUID, install: UUID, snapshot: Any) -> bool:
        events.append(("snapshot", snapshot.version))
        return True

    monkeypatch.setattr(runtime, "provision_tenant", provision)
    monkeypatch.setattr(runtime, "suspend_tenant", suspend)
    monkeypatch.setattr(runtime, "publish_snapshot", publish)

    def tenant_response(request: httpx.Request) -> httpx.Response:
        if request.url.path == Endpoint.ORG_VERSION.value:
            return httpx.Response(200, json={"authz_version": 4, "timezone": "UTC"})
        if request.url.path == Endpoint.ORG_SNAPSHOT.value:
            return httpx.Response(200, json=org_page())
        return setup.response(request)

    def make(_: Any) -> ZensClient:
        return ZensClient("https://zens.test", transport=httpx.MockTransport(tenant_response))

    # Pairing bootstrap uses an independent transport; tenant tokens use the real verifier.
    service = runtime.BridgeRuntime(cast(Database, fake), settings, FastAPI(), paired, make=make)
    try:
        await service.refresh()
        assert ("snapshot", 4) in events
        raw["status"] = "revoked"
        await service.refresh()
        assert ("suspend", "installation_revoked") in events
        assert not service._tenants
    finally:
        await service.aclose()
        await setup.client.aclose()


@pytest.mark.asyncio
async def test_pairing_retry_and_post_listen_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    setup = Setup()
    settings = load_settings(base_env(), Role.SERVER)
    paired = paired_fixture(setup, setup.client)
    outcomes: list[Any] = [None, paired]

    async def load(*args: Any, **kwargs: Any) -> PairedSso | None:
        return cast(PairedSso | None, outcomes.pop(0))

    async def one(*args: Any, **kwargs: Any) -> bool:
        return True

    monkeypatch.setattr(runtime, "load_paired_sso", load)
    monkeypatch.setattr(runtime, "pair_once", one)
    service = runtime.BridgeRuntime(cast(Database, RecordingMeta()), settings, FastAPI(), None)
    try:
        assert await service.pair_step() == 0
        assert service.paired is paired
        from datafoundation.api.errors import install_error_handlers

        install_error_handlers(service.app)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=service.app), base_url="https://df.test"
        ) as browser:
            check = await browser.post(
                "/zens/v1/mcp", headers={"ZenS-Protocol-Version": "1.0"}, json={}
            )
            assert check.status_code == 401
        assert await service.pair_step() == 60
    finally:
        await service.aclose()

    async def missing(*args: Any, **kwargs: Any) -> None:
        return None

    failures = [
        BridgeError("retry_later", 429, 47),
        BridgeError("callback_unreachable", 422),
        BridgeError("callback_unreachable", 422),
        BridgeError("callback_unreachable", 422),
    ]

    async def failed(*args: Any, **kwargs: Any) -> bool:
        raise failures.pop(0)

    monkeypatch.setattr(runtime, "load_paired_sso", missing)
    monkeypatch.setattr(runtime, "pair_once", failed)
    retry = runtime.BridgeRuntime(cast(Database, RecordingMeta()), settings, FastAPI(), None)
    assert await retry.pair_step() == 47
    assert await retry.pair_step() == 30
    assert await retry.pair_step() == 30
    assert await retry.pair_step() == 30
    assert await retry.pair_step() == 60
    stop = asyncio.Event()
    stop.set()
    await retry.run(stop, lambda: False)
    await retry.aclose()


@pytest.mark.asyncio
async def test_runtime_rejects_inconsistent_installation_pages() -> None:
    setup = Setup()
    raw = pair_result()["installations"][0]
    cases = (
        {"items": [raw], "total": "1"},
        {"items": [], "total": 1},
    )
    try:
        for page in cases:
            client = ZensClient(
                "https://zens.test",
                transport=httpx.MockTransport(lambda _, page=page: httpx.Response(200, json=page)),
            )
            try:
                with pytest.raises(pairing.PairingError):
                    await runtime.installation_list(paired_fixture(setup, client))
            finally:
                await client.aclose()
    finally:
        await setup.client.aclose()


@pytest.mark.asyncio
async def test_runtime_no_installs_and_terminal_pairing(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = load_settings(base_env(), Role.SERVER)

    async def absent(*args: Any, **kwargs: Any) -> None:
        return None

    async def nothing(*args: Any, **kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(runtime, "load_paired_sso", absent)
    monkeypatch.setattr(runtime, "pair_once", nothing)
    service = runtime.BridgeRuntime(cast(Database, RecordingMeta()), settings, FastAPI(), None)
    assert await service.pair_step() == 60
    await service.refresh()

    async def malformed(*args: Any, **kwargs: Any) -> bool:
        raise pairing.PairingError()

    monkeypatch.setattr(runtime, "pair_once", malformed)
    assert await service.pair_step() == 60
    assert service._pair_finished
    stop = asyncio.Event()

    async def stop_after_step() -> float:
        stop.set()
        return 0

    monkeypatch.setattr(service, "pair_step", stop_after_step)
    await service.run(stop, lambda: True)
    await service.aclose()


@pytest.mark.asyncio
async def test_runtime_preserves_operator_suspension_and_org_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = Setup()
    settings = load_settings(base_env(), Role.SERVER)
    paired = paired_fixture(setup, setup.client)
    fake = RecordingMeta(
        rows=[
            {"status": "suspended", "suspended_reason": "operator"},
            {"status": "suspended", "suspended_reason": "installation_disabled"},
        ]
    )
    events: list[str] = []

    async def provision(db: Database, tenant: UUID, install: Installation) -> ProvisionResult:
        events.append("provision")
        return ProvisionResult(tenant, False)

    async def resume(db: Database, tenant: UUID, *, automatic: bool = False) -> None:
        assert automatic is True  # runtime may not override an operator suspension
        events.append("resume")

    monkeypatch.setattr(runtime, "provision_tenant", provision)
    monkeypatch.setattr(runtime, "resume_tenant", resume)

    def no_client(_: Any) -> ZensClient:
        raise AssertionError("operator-suspended or no org scope cannot contact upstream")

    service = runtime.BridgeRuntime(
        cast(Database, fake), settings, FastAPI(), paired, make=no_client
    )
    try:
        i = Installation(uuid4(), uuid4(), "active", ())
        await service._reconcile(uuid4(), i, paired)
        assert events == ["provision"]
        await service._reconcile(uuid4(), i, paired)
        assert events == ["provision", "provision", "resume"]
    finally:
        await service.aclose()


@pytest.mark.asyncio
async def test_complete_list_missing_and_global_denial_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = Setup()
    settings = load_settings(base_env(), Role.SERVER)
    tenant = uuid4()

    class Local(RecordingMeta):
        async def fetch(self, sql: str, *args: Any) -> list[Any]:
            return [{"id": tenant, "status": "active"}]

    fake = Local(
        rows=[
            {"status": "active", "suspended_reason": ""},
            {"status": "active", "suspended_reason": ""},
        ]
    )
    actions: list[str] = []

    async def suspend(db: Database, tid: UUID, reason: str, clock: Any) -> int:
        assert tid == tenant
        actions.append(reason)
        return 1

    monkeypatch.setattr(runtime, "suspend_tenant", suspend)
    requests = 0

    def denied(_: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(
            403, json={"error": {"code": "extension_disabled", "message": "denied"}}
        )

    client = ZensClient(settings.zens_url, transport=httpx.MockTransport(denied))
    paired = paired_fixture(setup, client)
    service = runtime.BridgeRuntime(cast(Database, fake), settings, FastAPI(), paired)
    try:
        # Missing rows are evaluated only after a complete confirmed list.
        await service._missing({tenant})
        assert not actions
        await service._missing(set())
        assert actions == ["installation_revoked"]
        await service.refresh()
        assert actions == ["installation_revoked", "installation_disabled"]
        await service.refresh()
        assert requests == 1  # global 403 cooldown
    finally:
        await service.aclose()
        await setup.client.aclose()
