"""Deterministic metadata branches paired with actual source/action generation live test."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest

from datafoundation.connect import catalog_read as read
from datafoundation.connect import catalog_refresh as refresh
from datafoundation.connect.repository import SourceConflict
from datafoundation.policy.decision import ColumnSpec, DatasetSpec, Grant, PolicyPrincipal
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Database
from datafoundation.tenancy.principal import Principal

TENANT, USER, SOURCE, DS, DISCOVERY, OLD, ID, AMOUNT, DROPPED, EXCLUDED = (
    UUID(int=i) for i in range(1, 11)
)
NOW = datetime(2026, 12, 24, tzinfo=UTC)
P = cast(
    Principal, SimpleNamespace(tenant_id=TENANT, user_id=USER, name="fixture", has=lambda _: True)
)
D = DatasetSpec(
    TENANT,
    DS,
    "src",
    "orders",
    "federated",
    (
        ColumnSpec(ID, "id", "id", "INTEGER", "internal"),
        ColumnSpec(AMOUNT, "amount", "amount", "INTEGER", "internal"),
        ColumnSpec(DROPPED, "dropped", "dropped", "VARCHAR", "internal"),
        ColumnSpec(EXCLUDED, "_df_excluded", "note", "VARCHAR", "secret", removed=True),
    ),
)
OWNER = Snapshot(
    PolicyPrincipal(TENANT, "member", "web", user_id=USER, account_role="owner", policy_version=3),
    (),
    (D,),
)
MEMBER = PolicyPrincipal(TENANT, "member", "web", user_id=USER, policy_version=3)
NATIVE = {
    "driver": "postgresql",
    "system_identifier": "123",
    "database_oid": 1,
    "relation_oid": 2,
    "config_version": 1,
}
BASE: dict[str, Any] = {"if_updated_at": NOW, "policy_version": 3, "source_config_version": 1}


def old(id: UUID, name: str, engine: str = "VARCHAR", **kwargs: Any) -> dict[str, Any]:
    return {
        "id": id,
        "name": name,
        "source_column": name,
        "ordinal": id.int,
        "logical_type": "integer" if engine == "INTEGER" else "string",
        "engine_type": engine,
        "nullable": False,
        "semantic_type": None,
        "sensitivity": "internal",
        "suspected_credential": False,
        "is_system": False,
        "removed_at": None,
        **kwargs,
    }


def current(
    name: str, logical: str = "string", native: str = "text", nullable: bool = False
) -> dict[str, Any]:
    return {"name": name, "logical_type": logical, "native_type": native, "nullable": nullable}


class Recording:
    def __init__(self) -> None:
        self.row: dict[str, Any] | None = {
            "id": DS,
            "origin": "table",
            "upstream_deleted": False,
            "updated_at": NOW,
            "source_id": SOURCE,
            "physical": json.dumps(
                {
                    "schema": "public",
                    "table": "orders",
                    "config_version": 1,
                    "discovery_id": str(OLD),
                    "native_identity": NATIVE,
                }
            ),
            "schema_drift": json.dumps({"changed_type_column_ids": [str(AMOUNT)]}),
            "required_filters": [],
        }
        self.source: dict[str, Any] | None = {
            "id": SOURCE,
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
            "config_version": 1,
            "truncated": False,
        }
        self.obj: dict[str, Any] | None = {
            "id": UUID(int=50),
            "hidden": False,
            "object_kind": "table",
            "primary_key": ["id"],
            "row_estimate": 10,
            "native_identity": json.dumps(NATIVE),
        }
        self.old = [
            old(ID, "id", "INTEGER"),
            old(AMOUNT, "amount", "INTEGER"),
            old(DROPPED, "dropped"),
            old(EXCLUDED, "_df_excluded", source_column="note", is_system=True, removed_at=NOW),
        ]
        self.current = [
            current("id", "integer", "integer", True),
            current("amount", "integer", "bigint"),
            current("new_name"),
            current("password"),
            current("unknown", "unknown", "inet"),
            current("note"),
        ]
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.features = True

    async def fetchval(self, sql: str, *args: Any) -> Any:
        return NOW

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        if "FROM df.datasets" in sql:
            return self.row
        if "FROM df.sources" in sql:
            return self.source
        if "FROM df.source_discoveries" in sql:
            return self.discovery
        return self.obj

    async def fetch(self, sql: str, *args: Any) -> Any:
        if "FROM df.source_discoveries" in sql:
            return []
        if "feature_grants" in sql:
            return (
                [{"role_key": "member", "features": ["df.dataset.manage"]}] if self.features else []
            )
        if "FROM df.dataset_columns" in sql:
            return self.old
        return self.current

    async def execute(self, sql: str, *args: Any) -> None:
        self.calls.append((sql, args))


class DB:
    def __init__(self, tx: Recording) -> None:
        self.tx = tx

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Recording]:
        assert tenant == TENANT
        yield self.tx


@pytest.fixture
def fixture(monkeypatch: pytest.MonkeyPatch) -> tuple[refresh.CatalogRefresh, Recording]:
    tx = Recording()

    async def active(*args: Any) -> None:
        pass

    async def policy(*args: Any) -> Snapshot:
        return OWNER

    async def audit(*args: Any, **kwargs: Any) -> None:
        tx.calls.append(("audit", ()))

    async def detail(*args: Any) -> read.DatasetDetail:
        return read.DatasetDetail(
            id=DS,
            space="src",
            name="orders",
            full_name="src.orders",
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
            freshness=read.CatalogFreshness(last_loaded_at=None, last_snapshot_id=None, stale=True),
            quality_status="unknown",
            schema_drift=None,
            upstream_deleted=False,
            my_actions=["discover", "manage"],
            created_at=NOW,
            updated_at=NOW,
            columns=[],
            policy_version=3,
        )

    monkeypatch.setattr(refresh, "_active", active)
    monkeypatch.setattr(refresh, "load_snapshot_tx", policy)
    monkeypatch.setattr(refresh, "record", audit)
    monkeypatch.setattr(read.CatalogRead, "detail", detail)
    return refresh.CatalogRefresh(cast(Database, DB(tx))), tx


@pytest.mark.asyncio
async def test_refresh_retires_id_and_never_restores_exclusion(
    fixture: tuple[refresh.CatalogRefresh, Recording],
) -> None:
    svc, tx = fixture
    observed = await svc.refresh(P, DS, refresh.DirectRefreshBody(**BASE))
    assert observed.refresh_pending and observed.reviewable_new_columns == ["new_name"]
    inserts = [args for sql, args in tx.calls if "INSERT INTO df.dataset_columns" in sql]
    assert any(args[4] == "amount" and args[0] != AMOUNT for args in inserts)
    assert any(args[4].startswith("_df_excluded_") and args[5] == "password" for args in inserts)
    assert not any(args[5] in ("note", "new_name") for args in inserts)
    assert any(
        "removed_at=clock_timestamp()" in sql and args[0] == DROPPED for sql, args in tx.calls
    )
    assert any("name=$2,removed_at" in sql and args[0] == AMOUNT for sql, args in tx.calls)
    assert any("nullable=$2" in sql for sql, _ in tx.calls) and ("audit", ()) in tx.calls
    assert any("policy_version" in sql for sql, _ in tx.calls)
    tx.calls.clear()
    confirmed = await svc.refresh(
        P, DS, refresh.DirectRefreshBody(**BASE, confirm_new_columns=["new_name"])
    )
    assert not confirmed.refresh_pending and not confirmed.reviewable_new_columns
    assert any(
        args[4] == "new_name" and args[10] == "masked"
        for sql, args in tx.calls
        if "INSERT INTO df.dataset_columns" in sql
    )
    assert refresh._higher("secret", "public") == "secret"
    assert refresh._higher("unrecognized", "internal") == "secret"
    for names in (["note"], ["password"], ["new_name", "new_name"]):
        with pytest.raises(SourceConflict, match="validation_failed"):
            await svc.refresh(P, DS, refresh.DirectRefreshBody(**BASE, confirm_new_columns=names))


@pytest.mark.asyncio
async def test_refresh_rejects_stale_or_legacy_proofs(
    fixture: tuple[refresh.CatalogRefresh, Recording], monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, tx = fixture
    body = refresh.DirectRefreshBody(**BASE)
    assert (
        tx.row is not None
        and tx.source is not None
        and tx.discovery is not None
        and tx.obj is not None
    )
    for key, value, code in [
        ("updated_at", datetime(2026, 12, 23, tzinfo=UTC), "version_conflict"),
        ("upstream_deleted", True, "source_state_invalid"),
        ("origin", "view_sql", "source_state_invalid"),
        ("physical", '{"schema":"public","table":"orders"}', "source_state_invalid"),
        ("schema_drift", '{"table_removed":true}', "source_state_invalid"),
        ("schema_drift", '{"changed_type_column_ids":42}', "source_state_invalid"),
        ("required_filters", ["amount"], "source_state_invalid"),
        ("required_filters", ["missing"], "source_state_invalid"),
    ]:
        original = tx.row[key]
        tx.row[key] = value
        with pytest.raises(SourceConflict, match=code):
            await svc.refresh(P, DS, body)
        tx.row[key] = original
    for key, value in (
        ("config_version", 2),
        ("discovery_status", "stale"),
        ("lifecycle", "disabled"),
    ):
        original = tx.source[key]
        tx.source[key] = value
        with pytest.raises(SourceConflict, match="source_state_invalid"):
            await svc.refresh(P, DS, body)
        tx.source[key] = original
    tx.discovery["truncated"] = True
    with pytest.raises(SourceConflict, match="source_state_invalid"):
        await svc.refresh(P, DS, body)
    tx.discovery["truncated"] = False
    tx.obj["hidden"] = True
    with pytest.raises(SourceConflict, match="source_state_invalid"):
        await svc.refresh(P, DS, body)
    tx.obj["hidden"] = False
    grant = Grant(
        TENANT,
        UUID(int=51),
        "member",
        str(USER),
        "dataset",
        str(DS),
        frozenset({"discover", "manage"}),
    )

    async def manager(*args: Any) -> Snapshot:
        return Snapshot(MEMBER, (grant,), (D,))

    monkeypatch.setattr(refresh, "load_snapshot_tx", manager)
    with pytest.raises(SourceConflict, match="permission_denied"):
        await svc.refresh(
            P, DS, refresh.DirectRefreshBody(**BASE, confirm_new_columns=["new_name"])
        )
    result = await svc.refresh(P, DS, body)
    assert result.refresh_pending and result.reviewable_new_columns == []
    tx.features = False
    with pytest.raises(SourceConflict, match="permission_denied"):
        await svc.refresh(P, DS, body)
