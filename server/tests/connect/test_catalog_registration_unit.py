"""Registration validation and exact policy boundaries without external I/O."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
from fastapi import FastAPI, Request

from datafoundation.api.errors import ApiError
from datafoundation.connect import catalog_read as read
from datafoundation.connect import catalog_registration as reg
from datafoundation.connect import catalog_routes as routes
from datafoundation.connect.direct_types import engine_type
from datafoundation.connect.repository import SourceConflict
from datafoundation.policy.decision import Grant, PolicyPrincipal
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Database
from datafoundation.tenancy.principal import Principal

TENANT, USER, SOURCE, OBJECT, DISCOVERY = (UUID(int=i) for i in range(1, 6))
NOW = datetime(2026, 12, 24, tzinfo=UTC)
P = cast(
    Principal, SimpleNamespace(tenant_id=TENANT, user_id=USER, name="fixture", has=lambda _: True)
)
OWNER = Snapshot(
    PolicyPrincipal(TENANT, "member", "web", user_id=USER, account_role="owner"), (), ()
)
MEMBER = PolicyPrincipal(TENANT, "member", "web", user_id=USER)
NATIVE = {
    "driver": "postgresql",
    "system_identifier": "123",
    "database_oid": 1,
    "relation_oid": 2,
    "config_version": 1,
}
BASE: dict[str, Any] = {
    "source_id": SOURCE,
    "source_config_version": 1,
    "object_id": OBJECT,
    "method": "table",
}


def col(name: str, logical: str = "string", native: str = "text") -> dict[str, Any]:
    return {"name": name, "logical_type": logical, "native_type": native, "nullable": False}


class Recording:
    def __init__(self) -> None:
        self.source: dict[str, Any] | None = {
            "id": SOURCE,
            "key": "tenant_data",
            "type": "postgresql",
            "lifecycle": "enabled",
            "config_version": 1,
            "connectivity_status": "ok",
            "connectivity_config_version": 1,
            "discovery_status": "succeeded",
        }
        self.discovery: dict[str, Any] | None = {
            "id": DISCOVERY,
            "status": "succeeded",
            "truncated": False,
            "config_version": 1,
        }
        self.obj: dict[str, Any] | None = {
            "id": OBJECT,
            "schema_name": "public",
            "object_name": "Orders",
            "object_kind": "table",
            "hidden": False,
            "primary_key": ["id"],
            "row_estimate": -1,
            "native_identity": json.dumps(NATIVE),
        }
        self.cols = [
            col("id", "integer", "integer"),
            col("api_key"),
            col("_df_system"),
            col("unknown", "unknown", "inet"),
        ]
        self.duplicate = False
        self.count = 0
        self.names: list[str] = []
        self.inserted: UUID | None = UUID(int=50)
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.features = True

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "EXISTS" in sql:
            return self.duplicate
        if "count(*)" in sql:
            return self.count
        if "INSERT INTO df.datasets" in sql:
            self.calls.append((sql, args))
            return self.inserted
        return NOW

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        if "df.sources" in sql:
            return self.source
        if "df.source_discoveries" in sql:
            return self.discovery
        return self.obj

    async def fetch(self, sql: str, *args: Any) -> Any:
        if "feature_grants" in sql:
            return (
                [{"role_key": "member", "features": ["df.dataset.manage"]}] if self.features else []
            )
        if "df.datasets" in sql:
            return [{"name": n} for n in self.names]
        return self.cols

    async def execute(self, sql: str, *args: Any) -> None:
        self.calls.append((sql, args))

    async def executemany(self, sql: str, args: Any) -> None:
        self.calls.append((sql, tuple(args)))


class DB:
    def __init__(self, tx: Recording) -> None:
        self.tx = tx

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Recording]:
        assert tenant == TENANT
        yield self.tx


@pytest.fixture
def fixture(monkeypatch: pytest.MonkeyPatch) -> tuple[reg.CatalogRegistration, Recording]:
    tx = Recording()

    async def active(*args: Any) -> None:
        pass

    async def policy(*args: Any) -> Snapshot:
        return OWNER

    async def audit(*args: Any, **kwargs: Any) -> None:
        tx.calls.append(("audit", ()))

    async def detail(*args: Any) -> read.DatasetDetail:
        return read.DatasetDetail(
            id=UUID(int=50),
            space="tenant_data",
            name="orders",
            full_name="tenant_data.orders",
            label="",
            description="",
            row_meaning="",
            kind="federated",
            storage=None,
            origin="table",
            source=None,
            primary_key=["id"],
            required_filters=[],
            api_only=False,
            owner=read.CatalogMember(id=USER, name="Owner"),
            row_estimate=None,
            large_table=False,
            freshness=read.CatalogFreshness(
                last_loaded_at=None, last_snapshot_id=None, stale=False
            ),
            quality_status="unknown",
            schema_drift=None,
            upstream_deleted=False,
            my_actions=["discover"],
            created_at=NOW,
            updated_at=NOW,
            columns=[],
        )

    monkeypatch.setattr(reg, "_active", active)
    monkeypatch.setattr(reg, "load_snapshot_tx", policy)
    monkeypatch.setattr(reg, "record", audit)
    monkeypatch.setattr(read.CatalogRead, "detail", detail)
    return reg.CatalogRegistration(cast(Database, DB(tx))), tx


def test_normalize_types_and_secret_guards() -> None:
    assert reg._key("Order Items", "t") == "order_items"
    assert reg._key("123", "t") == "t_123" and reg._key("中文", "c") == "c"
    literal = "xY0pQ9mN8lK7jH6gF5dS4aZ3"
    assert reg._key(literal, "c") != literal.lower()
    assert reg._unique("table", {"table", "table_2"}) == "table_3"
    with pytest.raises(SourceConflict, match="dataset_name_taken"):
        reg._unique("t", {"t", *(f"t_{i}" for i in range(2, 2002))})
    assert engine_type("integer", "smallint") == "SMALLINT"
    assert engine_type("decimal(38,10)", "numeric") == "DECIMAL(38,10)"
    assert engine_type("unknown", "inet") is None
    result = reg._columns(
        [col("a"), col("A"), col(literal), col("_df_hidden"), col("invalid", "unknown")], []
    )
    assert [c.name for c in result[:2]] == ["a", "a_2"]
    assert result[-1].rule.suspected_credential and result[-1].rule.sensitivity == "secret"
    for hidden in (["missing"], ["a", "a"], ["a"]):
        with pytest.raises(SourceConflict, match="validation_failed"):
            reg._columns([col("a")], list(hidden))


@pytest.mark.asyncio
async def test_bound_registration_and_conflicts(
    fixture: tuple[reg.CatalogRegistration, Recording], monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, tx = fixture
    valid = reg.DatasetRegistration(**BASE)
    assert (await svc.register(P, valid)).name == "orders"
    assert any("lineage_edges" in sql for sql, _ in tx.calls)
    assert any("policy_version" in sql for sql, _ in tx.calls)
    assert "audit" in [sql for sql, _ in tx.calls]
    for body, code in (
        (BASE | {"method": "view_sql"}, "dataset_sql_forbidden"),
        (BASE | {"method": "endpoint"}, "validation_failed"),
        (BASE | {"name": "df_table"}, "validation_failed"),
        (BASE | {"name": "_table"}, "validation_failed"),
        (BASE | {"primary_key": ["unknown"]}, "validation_failed"),
        (BASE | {"required_filters": ["api_key"]}, "validation_failed"),
    ):
        with pytest.raises(SourceConflict, match=code):
            await svc.register(P, reg.DatasetRegistration.model_validate(body))

    async def enqueue(*args: Any, **kwargs: Any) -> UUID:
        assert kwargs["kind"] == "ai_catalog"
        tx.calls.append(("catalog_job", ()))
        return UUID(int=99)

    monkeypatch.setattr(reg, "enqueue", enqueue)
    scheduled = await svc.register(P, valid, catalog_ready=True, request_id=UUID(int=90))
    assert scheduled.catalog_job_id == UUID(int=99) and ("catalog_job", ()) in tx.calls
    tx.names = ["orders"]
    with pytest.raises(SourceConflict, match="dataset_name_taken"):
        await svc.register(P, reg.DatasetRegistration(**BASE, name="orders"))
    assert (await svc.register(P, valid)).name == "orders"
    tx.duplicate = True
    with pytest.raises(SourceConflict, match="dataset_name_taken"):
        await svc.register(P, valid)
    tx.duplicate = False
    tx.count = 2000
    with pytest.raises(SourceConflict, match="permission_denied"):
        await svc.register(P, valid)
    tx.count = 0
    assert tx.source is not None
    for field, value in (
        ("type", "mysql"),
        ("lifecycle", "disabled"),
        ("config_version", 2),
        ("connectivity_config_version", 2),
        ("connectivity_status", "failed"),
        ("discovery_status", "never"),
    ):
        old = tx.source[field]
        tx.source[field] = value
        with pytest.raises(SourceConflict, match="source_state_invalid"):
            await svc.register(P, valid)
        tx.source[field] = old
    copy = tx.source
    tx.source = None
    with pytest.raises(SourceConflict, match="source_not_found"):
        await svc.register(P, valid)
    tx.source = copy
    assert tx.discovery is not None
    tx.discovery["truncated"] = True
    with pytest.raises(SourceConflict, match="source_state_invalid"):
        await svc.register(P, valid)
    tx.discovery["truncated"] = False
    assert tx.obj is not None
    tx.obj["hidden"] = True
    with pytest.raises(SourceConflict, match="source_object_not_found"):
        await svc.register(P, valid)
    tx.obj["hidden"] = False
    tx.obj["object_kind"] = "view"
    with pytest.raises(SourceConflict, match="source_state_invalid"):
        await svc.register(P, valid)
    tx.obj["object_kind"] = "table"
    tx.inserted = None
    with pytest.raises(SourceConflict, match="dataset_name_taken"):
        await svc.register(P, valid)
    tx.inserted = UUID(int=50)

    async def nonowner(*args: Any) -> Snapshot:
        return Snapshot(MEMBER, (), ())

    monkeypatch.setattr(reg, "load_snapshot_tx", nonowner)
    with pytest.raises(SourceConflict, match="source_not_found"):
        await svc.register(P, valid)
    grant = Grant(
        TENANT,
        UUID(int=60),
        "member",
        str(USER),
        "source",
        str(SOURCE),
        frozenset({"discover", "manage"}),
    )

    async def source_manager(*args: Any) -> Snapshot:
        return Snapshot(MEMBER, (grant,), ())

    monkeypatch.setattr(reg, "load_snapshot_tx", source_manager)
    with pytest.raises(SourceConflict, match="permission_denied"):
        await svc.register(P, valid)
    tx.features = False
    with pytest.raises(SourceConflict, match="permission_denied"):
        await svc.register(P, valid)
    request = Request({"type": "http", "app": FastAPI()})
    request.app.state.db = svc.db
    monkeypatch.setattr(routes, "current_principal", lambda _: P)
    with pytest.raises(ApiError, match="permission_denied"):
        await routes.register_dataset(request, valid)
