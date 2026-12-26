from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
from fastapi import FastAPI, Request

from datafoundation.api.errors import ApiError
from datafoundation.connect import catalog_read as read
from datafoundation.connect import catalog_routes as routes
from datafoundation.connect.repository import SourceConflict
from datafoundation.policy.decision import (
    ColumnSpec,
    DatasetSpec,
    Grant,
    PolicyError,
    PolicyPrincipal,
    decide,
)
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Database
from datafoundation.tenancy.principal import Principal

TENANT, USER, SOURCE, DS, PUBLIC, SECRET, REMOVED, SYSTEM, ACTION = (
    UUID(int=i) for i in range(1, 10)
)
NOW = datetime(2026, 12, 24, tzinfo=UTC)
P = cast(
    Principal,
    SimpleNamespace(
        tenant_id=TENANT,
        user_id=USER,
        session_id=UUID(int=100),
        tenant_suspended=False,
        has=lambda _: True,
    ),
)
COLUMNS = (
    ColumnSpec(PUBLIC, "amount", "amount", "VARCHAR", "public"),
    ColumnSpec(SECRET, "hidden", "hidden", "VARCHAR", "secret"),
    ColumnSpec(REMOVED, "removed", "removed", "VARCHAR", "public", removed=True),
    ColumnSpec(SYSTEM, "_df_system", "_df_system", "VARCHAR", "internal"),
)
D = DatasetSpec(TENANT, DS, "raw", "orders", "lake", COLUMNS)
G = Grant(
    TENANT,
    UUID(int=12),
    "member",
    str(USER),
    "dataset",
    str(DS),
    frozenset({"discover", "query", "manage"}),
    {"col": str(PUBLIC), "op": "eq", "value": "east"},
)
A = Grant(TENANT, UUID(int=13), "member", str(USER), "action", str(ACTION), frozenset({"discover"}))
SNAP = Snapshot(PolicyPrincipal(TENANT, "member", "web", user_id=USER), (G, A), (D,))
OWNER = Snapshot(
    PolicyPrincipal(TENANT, "member", "web", user_id=USER, account_role="owner"), (), (D,)
)
DRIFT = {
    "reason": "source_schema_changed",
    "changed_type_column_ids": [str(PUBLIC), str(SECRET), str(REMOVED), str(SYSTEM), 7],
    "removed_column_ids": [str(REMOVED)],
    "columns_added": True,
}


def row(**kwargs: Any) -> dict[str, Any]:
    return {
        "id": DS,
        "space": "raw",
        "name": "orders",
        "label": "Orders",
        "description": "Inventory metadata",
        "row_meaning": "order",
        "kind": "lake",
        "storage": "file_snapshot",
        "origin": "upload",
        "source_id": None,
        "source_name": None,
        "source_key": None,
        "source_lifecycle": None,
        "primary_key": ["amount", "hidden", "removed"],
        "required_filters": ["hidden"],
        "api_has_required_params": False,
        "owner_id": USER,
        "owner_name": None,
        "row_estimate": 6000000,
        "schema_drift": json.dumps(DRIFT),
        "upstream_deleted": False,
        "last_loaded_at": None,
        "last_snapshot_id": None,
        "quality_status": "ok",
        "created_at": NOW,
        "updated_at": NOW,
        "physical": '{"path":"synthetic"}',
        "file_status": "ready",
        "active_catalog_columns": ["amount", "hidden"],
        "config_version": None,
        "connectivity_config_version": None,
        "discovery_status": None,
        **kwargs,
    }


def col(id: UUID, name: str, **kwargs: Any) -> dict[str, Any]:
    return {
        "id": id,
        "name": name,
        "label": name,
        "logical_type": "string",
        "engine_type": "VARCHAR",
        "nullable": True,
        "semantic_type": None,
        "sensitivity": "public",
        "sensitivity_pending": False,
        "sensitivity_auto_raised": False,
        "mask_fn": None,
        "description": "",
        "is_system": False,
        "suspected_credential": False,
        "deprecated": False,
        "removed_at": None,
        **kwargs,
    }


class Tx:
    def __init__(self) -> None:
        self.data = [row()]
        self.actions = [
            {
                "id": ACTION,
                "key": "inventory",
                "name": "Inventory",
                "description": "Synthetic action",
            },
            {"id": UUID(int=50), "key": "hidden", "name": "hidden", "description": "hidden"},
        ]

    async def fetchval(self, sql: str, *args: Any) -> Any:
        return True if "EXISTS" in sql else NOW

    async def fetch(self, sql: str, *args: Any) -> Any:
        if "FROM df.dataset_columns WHERE dataset_id" in sql:
            return [
                col(PUBLIC, "amount"),
                col(SECRET, "hidden", sensitivity="secret"),
                col(REMOVED, "removed", removed_at=NOW),
                col(SYSTEM, "_df_system", is_system=True),
            ]
        if "feature_grants" in sql:
            return [{"role_key": "member", "features": ["df.catalog.view"]}]
        if "df.actions" in sql:
            return self.actions
        return [r for r in self.data if args[0] is None or r["id"] == args[0]]


class DB:
    def __init__(self, tx: Tx) -> None:
        self.tx = tx

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Tx]:
        assert tenant == TENANT
        yield self.tx


def test_drift_and_read_projection() -> None:
    decisions = read._decisions(SNAP, D, NOW)
    assert read.safe_drift(None, D, decisions["discover"], decisions["manage"]) is None
    invalid_drift: tuple[object, ...] = ("bad", [])
    for raw in invalid_drift:
        assert read.safe_drift(raw, D, decisions["discover"], decisions["manage"]) == {
            "reason": "schema_changed"
        }
    assert read.safe_drift(DRIFT, D, decisions["discover"], decisions["manage"]) == {
        "reason": "source_schema_changed",
        "visible_changed_columns": ["amount"],
    }
    result = read._read(cast(Any, row()), D, decisions, SNAP, NOW)
    assert (
        result.row_estimate is None
        and result.primary_key == ["amount"]
        and result.required_filters == []
    )
    assert result.source is None and not result.large_table
    owner = read._decisions(OWNER, D, NOW)
    result = read._read(
        cast(
            Any,
            row(
                kind="api",
                source_id=SOURCE,
                source_name="upstream",
                source_key="fixture",
                source_lifecycle="enabled",
                config_version=2,
                connectivity_config_version=2,
                physical='{"config_version":1}',
            ),
        ),
        D,
        owner,
        OWNER,
        NOW,
    )
    assert (
        result.source is not None
        and result.large_table
        and result.api_only
        and result.freshness.stale
    )
    assert read._score("ＩＮＶＥＮＴＯＲＹ", "inventory") == 1
    assert read._score("orders", "raw.orders") == 0.8
    assert read._score("z", "orders") == 0 and read._score("ordx", "orders") > 0
    assert read._score("zz", "orders") == 0


@pytest.mark.asyncio
async def test_catalog_services_and_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    async def snapshot(*args: Any, **kwargs: Any) -> Snapshot:
        return SNAP

    monkeypatch.setattr(read, "load_snapshot_tx", snapshot)
    tx = Tx()
    db = cast(Database, DB(tx))
    svc = read.CatalogRead(db)
    assert (await svc.detail(P, DS)).columns[0].name == "amount"
    assert (
        await svc.list(
            P, space="raw", kind="lake", quality_status="ok", owner_id=USER, sort="-updated_at"
        )
    ).total == 1
    assert (await svc.list(P, space="dwd")).total == 0
    assert (await svc.tree(P)).spaces[0].datasets[0].queryable
    assert (await svc.search(P, "inventory", ("dataset", "action"))).total == 2
    assert (await svc.search(P, "foo", ("metric",))).total == 0
    for kwargs in ({"limit": 0}, {"offset": -1}, {"q": "x" * 201}, {"sort": "invalid"}):
        with pytest.raises(SourceConflict, match="validation_failed"):
            await svc.list(P, **kwargs)
    for q, kinds, limit in (("", (), 20), ("", ("unknown",), 20), ("", ("dataset",), 51)):
        with pytest.raises(SourceConflict, match="validation_failed"):
            await svc.search(P, q, kinds, limit)
    app = FastAPI()
    app.state.db = db
    monkeypatch.setattr(routes, "current_principal", lambda _: P)
    request = Request({"type": "http", "app": app})
    assert (await routes.list_datasets(request)).total == 1
    assert (await routes.catalog_tree(request)).spaces
    assert (await routes.search_catalog(request)).total == 2
    with pytest.raises(ApiError):
        await routes.list_datasets(request, limit=0)
    with pytest.raises(ApiError):
        await routes.search_catalog(request, kinds="")
    tx.data = [row(id=UUID(int=90))]
    with pytest.raises(SourceConflict, match="dataset_not_found"):
        await svc.detail(P, DS)
    tx.data = [row()] * 5001
    with pytest.raises(SourceConflict, match="source_state_invalid"):
        await svc.list(P)
    tx.actions = tx.actions[:1] * 5001
    with pytest.raises(SourceConflict, match="source_state_invalid"):
        await svc.search(P, "", ("action",))

    async def denied(*args: Any, **kwargs: Any) -> Snapshot:
        raise PolicyError("fixture denied")

    monkeypatch.setattr(read, "load_snapshot_tx", denied)
    with pytest.raises(ApiError):
        await routes.catalog_tree(request)


@pytest.mark.asyncio
async def test_legacy_active_system_metadata_is_not_query_or_retire_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy = replace(D, columns=(*D.columns[:-1], replace(D.columns[-1], is_system=True)))
    current_owner = replace(OWNER, datasets=(legacy,))
    with pytest.raises(PolicyError, match="native system shape unavailable"):
        decide(current_owner.principal, legacy, "query", (), NOW)

    async def snapshot(*args: Any, **kwargs: Any) -> Snapshot:
        return current_owner

    async def unexpected_retire(*args: Any, **kwargs: Any) -> bool:
        pytest.fail("metadata-only decisions must not become retire authority")

    monkeypatch.setattr(read, "load_snapshot_tx", snapshot)
    monkeypatch.setattr(read, "can_retire", unexpected_retire)
    tx = Tx()
    # A real file-ready metadata shape would otherwise satisfy a UI admission
    # hint with the current owner's unrestricted query grant.
    tx.data = [row(row_estimate=2, required_filters=[], schema_drift=None)]
    svc = read.CatalogRead(cast(Database, DB(tx)))
    detail = await svc.detail(P, DS)
    assert {c.name for c in detail.columns} == {"amount", "hidden"}
    assert detail.row_estimate is None and not detail.large_table
    assert not detail.freshness.stale and "query" in detail.my_actions
    assert "retire" not in detail.my_actions
    assert not (await svc.tree(P)).spaces[0].datasets[0].queryable
    assert (await svc.list(P)).total == 1
    assert (await svc.search(P, "inventory", ("dataset",))).total == 1

    current_member = replace(SNAP, datasets=(legacy,))
    decisions = read._decisions(current_member, legacy, NOW)
    assert decisions["query"].allowed and SYSTEM not in decisions["query"].cols
    assert decisions["query"].rows.sql(dialect="duckdb") != "TRUE"
    for malformed in (
        replace(G, row_filter={"col": str(SYSTEM), "op": "eq", "value": "synthetic"}),
        replace(G, column_rules={str(SYSTEM): "visible"}),
    ):
        denied = read._decisions(replace(current_member, grants=(malformed,)), legacy, NOW)
        assert not denied["query"].allowed and not denied["discover"].discoverable
    removed = replace(G, row_filter={"col": str(REMOVED), "op": "eq", "value": "synthetic"})
    denied_rows = read._decisions(replace(current_member, grants=(removed,)), legacy, NOW)
    assert denied_rows["query"].rows.sql(dialect="duckdb") == "FALSE"
