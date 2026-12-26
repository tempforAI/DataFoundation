"""Unit failure/permission/CAS contracts; actual PG and policy integration is live."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest

from datafoundation.config import Secret
from datafoundation.connect import service
from datafoundation.connect.egress import EgressDenied, EgressPolicy
from datafoundation.connect.postgres import ProbeResult
from datafoundation.connect.repository import CredentialStatus, SourceConflict
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.policy.decision import PolicyError
from datafoundation.store import Database
from datafoundation.tenancy.principal import Principal
from tests.support.source_epoch import legacy_epoch_rows

TENANT, USER, SOURCE = UUID(int=1), UUID(int=2), UUID(int=3)
NOW = datetime(2026, 12, 24, tzinfo=UTC)
CONFIG = PostgresConfig(host="8.8.8.8", database="sales", username="reader", sslmode="require")
SPEC = DatabaseSource("sales", "Sales", "postgresql", CONFIG)
PRINCIPAL = Principal(
    TENANT,
    "tenant",
    "active",
    UUID(int=4),
    USER,
    "person",
    "test@example.invalid",
    "owner",
    frozenset(),
    frozenset({"df.source.manage"}),
    None,
    NOW,
)
MASTER = Secret(base64.b64encode(bytes(32)).decode())


class MemoryTx:
    """Recording SQL adapter; assertions target call contracts, not database semantics."""

    allow = True
    active = True
    discover = True
    manage = True
    count = 0
    exists_key = False
    exists_name = False
    missing_credential = False
    dependency = False
    job_conflict = False

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.row: dict[str, Any] | None = {
            "id": SOURCE,
            "key": "sales",
            "name": "Sales",
            "type": "postgresql",
            "description": "",
            "config": CONFIG.model_dump_json(),
            "allow_actions": False,
            "max_concurrency": 4,
            "query_timeout_seconds": 30,
            "config_version": 1,
            "credential_version": 1,
            "lifecycle": "draft",
            "connectivity_status": "unknown",
            "connectivity_config_version": None,
            "discovery_status": "never",
            "updated_at": NOW,
        }

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.calls.append(sql)
        if "FROM df.tenants t JOIN" in sql:
            return self.active
        if "FOR UPDATE" in sql and "df.tenants" in sql:
            return TENANT
        if "FROM df.org_members" in sql:
            return self.allow
        if "clock_timestamp()" == sql.removeprefix("SELECT "):
            return NOW
        if "count(*) FROM df.sources" in sql:
            return self.count
        if "WHERE key=$1" in sql:
            return self.exists_key
        if "lower(name)" in sql:
            return self.exists_name
        if "INSERT INTO df.source_discoveries" in sql:
            return UUID(int=5)
        raise AssertionError(sql)

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.calls.append(sql)
        if self.row is None or self.row["lifecycle"] == "deleted":
            return None
        return self.row.copy()

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append(sql)
        assert self.row is not None
        if "lifecycle='enabled'" in sql:
            self.row["lifecycle"] = "enabled"
        elif "lifecycle='disabled'" in sql:
            self.row["lifecycle"] = "disabled"
        elif "lifecycle='deleted'" in sql:
            self.row["lifecycle"] = "deleted"
        elif "discovery_status='running'" in sql:
            self.row["discovery_status"] = "running"
        elif "SET name=$2" in sql:
            self.row.update(
                name=args[1],
                description=args[2],
                config=args[3],
                allow_actions=args[4],
                config_version=args[7],
            )
        return "OK"

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append(sql)
        if "FROM df.key_epoch_state" in sql:
            return legacy_epoch_rows(MASTER)
        if "UNION ALL" in sql:
            return [{"kind": "dataset", "id": UUID(int=99)}] if self.dependency else []
        if "lifecycle='enabled'" in sql:
            return [self.row.copy()] if self.row and self.row["lifecycle"] == "enabled" else []
        raise AssertionError(sql)


class MemoryDB:
    def __init__(self, tx: MemoryTx) -> None:
        self.tx = tx

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[MemoryTx]:
        assert tenant == TENANT
        yield self.tx


@pytest.fixture
def harness(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[service.SourceService, MemoryTx, list[str], dict[str, Any]]:
    tx = MemoryTx()
    calls: list[str] = []
    state: dict[str, Any] = {
        "probe_ok": True,
        "stale": False,
        "probe_applied": True,
        "dns": None,
        "policy_fail": False,
    }

    async def policy(*args: Any, **kwargs: Any) -> Any:
        if state["policy_fail"]:
            raise PolicyError("synthetic")
        return SimpleNamespace(principal=object(), grants=())

    def decide(*args: Any) -> bool:
        return tx.discover if args[3] == "discover" else tx.manage

    async def pin(*args: Any) -> None:
        if state["dns"]:
            raise EgressDenied(state["dns"], "synthetic")

    async def create(*args: Any, **kwargs: Any) -> UUID:
        calls.append("create")
        return SOURCE

    async def status(*args: Any) -> CredentialStatus:
        assert tx.row is not None
        return CredentialStatus(not tx.missing_credential, NOW, tx.row["credential_version"])

    async def load(*args: Any, **kwargs: Any) -> Secret:
        return Secret("synthetic")

    async def probe(*args: Any, **kwargs: Any) -> ProbeResult:
        assert tx.row is not None
        if state["stale"]:
            tx.row["config_version"] += 1
        return ProbeResult(
            state["probe_ok"], "ok" if state["probe_ok"] else "auth_failed", (), "", 1, NOW
        )

    async def record_probe(*args: Any) -> bool:
        assert tx.row is not None
        tx.row["connectivity_config_version"] = args[3]
        return bool(state["probe_applied"])

    async def replace_password(*args: Any, **kwargs: Any) -> int:
        assert tx.row is not None
        tx.row["config_version"] += 1
        return int(tx.row["config_version"])

    async def enable(*args: Any) -> int:
        assert tx.row is not None
        return int(tx.row["config_version"])

    async def enqueue(*args: Any, **kwargs: Any) -> UUID | None:
        return None if tx.job_conflict else UUID(int=7)

    async def audit(*args: Any, **kwargs: Any) -> UUID:
        calls.append(kwargs["action"])
        return UUID(int=8)

    for name, fn in (
        ("load_snapshot_tx", policy),
        ("decide_resource", decide),
        ("pin_target", pin),
        ("create_database_source", create),
        ("credential_status", status),
        ("load_password", load),
        ("probe_postgres", probe),
        ("record_probe", record_probe),
        ("replace_password", replace_password),
        ("require_verified_for_enable", enable),
        ("enqueue", enqueue),
        ("record", audit),
    ):
        monkeypatch.setattr(service, name, fn)
    return (
        service.SourceService(cast(Database, MemoryDB(tx)), MASTER, EgressPolicy("single")),
        tx,
        calls,
        state,
    )


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-05")
async def test_service_resource_visibility_and_creation_failures(harness: Any) -> None:
    svc, tx, calls, state = harness
    assert (await svc.get(PRINCIPAL, SOURCE)).id == SOURCE
    tx.active = False
    with pytest.raises(SourceConflict, match="permission_denied"):
        await svc.get(PRINCIPAL, SOURCE)
    tx.active = True
    tx.discover = False
    with pytest.raises(SourceConflict, match="source_not_found"):
        await svc.get(PRINCIPAL, SOURCE)
    tx.discover = True
    tx.manage = False
    with pytest.raises(SourceConflict, match="permission_denied"):
        await svc.test(PRINCIPAL, SOURCE)
    tx.manage = True
    state["policy_fail"] = True
    with pytest.raises(SourceConflict, match="permission_denied"):
        await svc.get(PRINCIPAL, SOURCE)
    with pytest.raises(SourceConflict, match="permission_denied"):
        await svc.test(PRINCIPAL, SOURCE)
    with pytest.raises(SourceConflict, match="permission_denied"):
        await svc.create(PRINCIPAL, SPEC, MASTER)
    state["policy_fail"] = False
    tx.allow = False
    with pytest.raises(SourceConflict, match="permission_denied"):
        await svc.create(PRINCIPAL, SPEC, MASTER)
    tx.allow = True
    state["dns"] = "egress_blocked"
    with pytest.raises(EgressDenied):
        await svc.create(PRINCIPAL, SPEC, MASTER)
    state["dns"] = "dns_failed"
    assert (await svc.create(PRINCIPAL, SPEC, MASTER)).lifecycle == "draft"
    state["dns"] = None
    tx.count = 50
    with pytest.raises(SourceConflict, match="permission_denied"):
        await svc.create(PRINCIPAL, SPEC, MASTER)
    tx.count = 0
    tx.exists_key = True
    with pytest.raises(SourceConflict, match="source_key_taken"):
        await svc.create(PRINCIPAL, SPEC, MASTER)
    tx.exists_key = False
    tx.exists_name = True
    with pytest.raises(SourceConflict, match="source_name_taken"):
        await svc.create(PRINCIPAL, SPEC, MASTER)
    assert calls == ["create", "source.create"]


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-05")
async def test_service_native_probe_cas_and_lifecycle(harness: Any) -> None:
    svc, tx, calls, state = harness
    assert (await svc.test(PRINCIPAL, SOURCE)).ok
    tx.row["type"] = "mysql"
    with pytest.raises(SourceConflict, match="source_type_unsupported"):
        await svc.test(PRINCIPAL, SOURCE)
    tx.row["type"] = "postgresql"
    state["stale"] = True
    with pytest.raises(SourceConflict, match="source_version_conflict"):
        await svc.test(PRINCIPAL, SOURCE)
    state["stale"] = False
    state["probe_applied"] = False
    with pytest.raises(SourceConflict, match="source_version_conflict"):
        await svc.test(PRINCIPAL, SOURCE)
    state["probe_applied"] = True
    tx.missing_credential = True
    with pytest.raises(SourceConflict, match="credential_missing"):
        await svc.enable(PRINCIPAL, SOURCE)
    tx.missing_credential = False
    tx.job_conflict = True
    with pytest.raises(SourceConflict, match="discovery_in_progress"):
        await svc.enable(PRINCIPAL, SOURCE)
    tx.job_conflict = False
    tx.row["lifecycle"] = "draft"  # simulated transaction rollback, live test proves DB behavior
    assert (await svc.enable(PRINCIPAL, SOURCE)).lifecycle == "enabled"
    assert await service.source_generation(tx) != service._hash([])
    state["probe_ok"] = False
    with pytest.raises(SourceConflict, match="source_test_failed"):
        await svc.replace_credential(PRINCIPAL, SOURCE, tx.row["config_version"], MASTER)
    state["probe_ok"] = True
    assert (
        await svc.replace_credential(PRINCIPAL, SOURCE, tx.row["config_version"], MASTER)
    ).credential_set
    tx.dependency = True
    impact = await svc.impact(PRINCIPAL, SOURCE)
    with pytest.raises(SourceConflict, match="source_in_use"):
        await svc.disable(PRINCIPAL, SOURCE, impact.digest)
    tx.dependency = False
    with pytest.raises(SourceConflict, match="impact_changed"):
        await svc.disable(PRINCIPAL, SOURCE, impact.digest)
    impact = await svc.impact(PRINCIPAL, SOURCE)
    with pytest.raises(SourceConflict, match="source_not_disabled"):
        await svc.delete(PRINCIPAL, SOURCE, impact.digest)
    disabled = await svc.disable(PRINCIPAL, SOURCE, impact.digest)
    assert disabled.lifecycle == "disabled"
    await svc.delete(PRINCIPAL, SOURCE, impact.digest)
    with pytest.raises(SourceConflict, match="source_not_found"):
        await svc.get(PRINCIPAL, SOURCE)
    assert "source.disable" in calls and "source.delete" in calls


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-05")
async def test_service_update_requires_verified_current_candidate(harness: Any) -> None:
    from dataclasses import replace

    svc, tx, calls, state = harness
    changed = replace(SPEC, config=CONFIG.model_copy(update={"database": "newdb"}))
    with pytest.raises(SourceConflict, match="source_version_conflict"):
        await svc.update(PRINCIPAL, SOURCE, 0, changed)
    assert (await svc.update(PRINCIPAL, SOURCE, 1, changed)).config_version == 2
    tx.row["lifecycle"] = "enabled"
    state["probe_ok"] = False
    with pytest.raises(SourceConflict, match="source_test_failed"):
        await svc.update(PRINCIPAL, SOURCE, 2, SPEC)
    assert json.loads(tx.row["config"])["database"] == "newdb"
    state["probe_ok"] = True
    state["stale"] = True
    with pytest.raises(SourceConflict, match="source_version_conflict"):
        await svc.update(PRINCIPAL, SOURCE, 2, SPEC)
    state["stale"] = False
    tx.exists_name = True
    with pytest.raises(SourceConflict, match="source_name_taken"):
        await svc.update(PRINCIPAL, SOURCE, tx.row["config_version"], SPEC)
    tx.exists_name = False
    assert not (await svc.update(PRINCIPAL, SOURCE, tx.row["config_version"], SPEC)).needs_retest
    assert calls.count("source.update") == 2


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-07")
async def test_manual_discovery_verified_generation_and_permission(
    harness: tuple[service.SourceService, MemoryTx, list[str], dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datafoundation.connect.discovery_enqueue import DiscoveryTicket

    svc, tx, calls, _ = harness
    assert tx.row is not None
    ticket = DiscoveryTicket(UUID(int=31), UUID(int=32))

    async def schedule(*args: Any) -> DiscoveryTicket:
        assert args[1:] == (TENANT, SOURCE, 1, USER)
        calls.append("schedule")
        return ticket

    monkeypatch.setattr(service, "schedule_discovery", schedule)
    with pytest.raises(SourceConflict, match="source_not_verified"):
        await svc.discover(PRINCIPAL, SOURCE)
    tx.row["connectivity_status"] = "ok"
    tx.row["connectivity_config_version"] = 1
    tx.missing_credential = True
    with pytest.raises(SourceConflict, match="credential_missing"):
        await svc.discover(PRINCIPAL, SOURCE)
    tx.missing_credential = False
    tx.manage = False
    with pytest.raises(SourceConflict, match="permission_denied"):
        await svc.discover(PRINCIPAL, SOURCE)
    tx.manage = True
    tx.row["type"] = "mysql"
    with pytest.raises(SourceConflict, match="source_type_unsupported"):
        await svc.discover(PRINCIPAL, SOURCE)
    tx.row["type"] = "postgresql"
    assert await svc.discover(PRINCIPAL, SOURCE) == ticket
    assert calls[-2:] == ["schedule", "source.discover"]


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-04")
async def test_source_update_rejects_stale_metadata_stamp(harness: Any) -> None:
    from dataclasses import replace
    from datetime import timedelta

    svc, tx, calls, _ = harness
    changed = replace(SPEC, name="New metadata")
    with pytest.raises(SourceConflict, match="source_version_conflict"):
        await svc.update(
            PRINCIPAL, SOURCE, 1, changed, expected_updated_at=NOW - timedelta(seconds=1)
        )
    assert not any("UPDATE df.sources" in sql for sql in tx.calls)
    assert "source.update" not in calls
    result = await svc.update(PRINCIPAL, SOURCE, 1, changed, expected_updated_at=NOW)
    assert result.config_version == 1 and result.name == "New metadata"


@pytest.mark.asyncio
async def test_registered_probe_wait_rechecks_authoritative_source_before_io(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from datafoundation.connect.source_slots import SourceSlots

    svc, tx, _calls, _state = harness
    pool = SourceSlots()
    monkeypatch.setattr(service, "SOURCE_SLOTS", pool)
    held = await pool.acquire(TENANT, SOURCE, 4, weight=4)
    seen = False
    original = vars(service)["probe_postgres"]

    async def probe(*args: Any, **kwargs: Any) -> ProbeResult:
        nonlocal seen
        seen = True
        return cast(ProbeResult, await original(*args, **kwargs))

    monkeypatch.setattr(service, "probe_postgres", probe)
    task = asyncio.create_task(svc.test(PRINCIPAL, SOURCE))
    await asyncio.sleep(0)
    assert not task.done() and not seen
    tx.row["max_concurrency"] = 2
    held.release()
    with pytest.raises(SourceConflict, match="source_version_conflict"):
        await task
    assert not seen and pool.active_weight(TENANT, SOURCE) == 0
    assert (await svc.test(PRINCIPAL, SOURCE)).ok
    assert seen and pool.active_weight(TENANT, SOURCE) == 0
