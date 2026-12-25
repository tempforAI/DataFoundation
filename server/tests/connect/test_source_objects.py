"""Non-live current source catalog ACL and hidden metadata projection tests."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any, cast
from uuid import UUID

import pytest

from datafoundation.connect import source_objects as o
from datafoundation.connect.native_identity import BoundIdentity, DatabaseIdentity, RelationIdentity
from datafoundation.policy.decision import ColumnSpec, DatasetSpec, PolicyPrincipal
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Database, Tx
from tests.connect.test_service_unit import NOW, PRINCIPAL, SOURCE, TENANT, USER

OBJ, VIEW, BATCH, DATASET, SECOND, ID, PRIVATE = (UUID(int=i) for i in range(20, 27))

BOUND = RelationIdentity(DatabaseIdentity("123", 42), 123).bind(1)
OBSERVED: dict[tuple[str, str], BoundIdentity | None] = {("public", "orders"): BOUND}


def snapshot() -> Snapshot:
    ds = DatasetSpec(
        TENANT,
        DATASET,
        "sales",
        "orders",
        "federated",
        (
            ColumnSpec(ID, "id", "id", "INTEGER", "public"),
            ColumnSpec(PRIVATE, "secret", "note", "VARCHAR", "secret"),
        ),
    )
    return Snapshot(PolicyPrincipal(TENANT, "member", "web", USER, account_role="owner"), (), (ds,))


class Memory:
    def __init__(self) -> None:
        self.source: dict[str, Any] | None = {"type": "postgresql", "config_version": 1}
        self.discovery: dict[str, Any] | None = {
            "id": BATCH,
            "seq": 1,
            "finished_at": NOW,
            "truncated": False,
            "config_version": 1,
            "diff": json.dumps(
                {
                    "complete": True,
                    "tables_added": [["public", "orders"]],
                    "tables_removed": [["private", "hidden"]],
                    "columns_changed": [
                        {
                            "schema": "public",
                            "table": "orders",
                            "columns_added": ["id", "note"],
                            "columns_removed": ["removed"],
                            "types_changed": ["id"],
                        }
                    ],
                }
            ),
        }
        self.datasets: list[dict[str, Any]] = []
        self.dataset_columns: list[dict[str, Any]] = []
        self.objects = [
            {
                "id": id,
                "schema_name": "public",
                "object_name": name,
                "object_kind": kind,
                "row_estimate": 2,
                "bytes_estimate": 10,
                "primary_key": ["id", "note"],
                "comment": "example private note",
                "hidden": False,
                "native_identity": BOUND.json(),
            }
            for id, name, kind in ((OBJ, "orders", "table"), (VIEW, "view", "view"))
        ]
        self.columns = [
            {
                "object_id": OBJ,
                "ordinal": i,
                "name": name,
                "native_type": "text",
                "logical_type": "string",
                "nullable": True,
                "comment": "private comment",
                "inferred": False,
            }
            for i, name in ((1, "id"), (2, "note"))
        ]
        self.column_args: tuple[Any, ...] | None = None
        self.feature = True

    async def fetchval(self, sql: str, *args: Any) -> Any:
        return self.feature

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        return self.source if "FROM df.sources" in sql else self.discovery

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if "FROM df.datasets" in sql:
            return self.datasets
        if "df.dataset_columns" in sql:
            return self.dataset_columns
        if "df.source_discoveries" in sql:
            return []
        if "df.source_object_columns" in sql:
            self.column_args = args
            allowed = set(zip(args[3], args[4], strict=True))
            return [
                c
                for c in self.columns
                if c["object_id"] in args[1]
                and (c["object_id"] in args[2] or (c["object_id"], c["name"]) in allowed)
            ]
        return self.objects

    def registered(self) -> None:
        self.datasets = [
            {
                "id": DATASET,
                "origin": "table",
                "schema_name": "public",
                "table_name": "orders",
                "required_filters": [],
                "physical": {
                    "schema": "public",
                    "table": "orders",
                    "config_version": 1,
                    "discovery_id": str(BATCH),
                    "native_identity": BOUND.json(),
                },
            }
        ]
        self.dataset_columns = [
            dict(
                id=id,
                dataset_id=DATASET,
                name=name,
                source_column=raw,
                sensitivity=sensitivity,
                removed_at=None,
                sensitivity_pending=False,
                suspected_credential=False,
                is_system=False,
            )
            for id, name, raw, sensitivity in (
                (ID, "id", "id", "public"),
                (PRIVATE, "secret", "note", "secret"),
            )
        ]


class Db:
    def __init__(self, memory: Memory) -> None:
        self.memory = memory

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Memory]:
        assert tenant == TENANT
        yield self.memory


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> tuple[Memory, Database, dict[str, Snapshot]]:
    memory = Memory()
    state = {"snapshot": snapshot()}

    async def active(*args: Any) -> None:
        pass

    async def snap(*args: Any) -> Snapshot:
        return state["snapshot"]

    monkeypatch.setattr(o, "_active", active)
    monkeypatch.setattr(o, "_policy_snapshot", snap)
    return memory, cast(Database, Db(memory)), state


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-07")
async def test_objects_hidden_filter_before_counts_and_diff(harness: Any) -> None:
    memory, db, _ = harness
    listed = await o.list_objects(db, PRINCIPAL, SOURCE, include_columns=True)
    assert listed["total"] == 2 and listed["items"][0]["comment"] == "example private note"
    memory.registered()
    listed = await o.list_objects(db, PRINCIPAL, SOURCE, q="orders", include_columns=True)
    assert listed["total"] == 1
    item = listed["items"][0]
    assert item["registered_dataset_id"] == DATASET and item["primary_key"] == []
    assert [c["name"] for c in item["columns"]] == ["id"] and item["comment"] == ""
    assert memory.column_args[2] == [] and memory.column_args[4] == ["id"]
    assert listed["discovery"]["diff"]["columns_changed"] == [
        {"schema": "public", "table": "orders", "columns_added": ["id"], "types_changed": ["id"]}
    ]
    assert "removed" not in str(listed["discovery"]["diff"])
    memory.feature = False
    listed = await o.list_objects(db, PRINCIPAL, SOURCE, kind="view", limit=1)
    assert listed["total"] == 1 and listed["items"][0]["columns"] is None
    assert listed["discovery"]["diff"] == {"complete": True}


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-07")
async def test_object_current_source_version_acl_and_bounds(harness: Any) -> None:
    memory, db, state = harness
    with pytest.raises(o.ObjectListFailure, match="validation_failed"):
        await o.list_objects(db, PRINCIPAL, SOURCE, limit=101)
    state["snapshot"] = replace(
        snapshot(), principal=replace(snapshot().principal, account_role="member")
    )
    with pytest.raises(o.ObjectListFailure):
        await o.list_objects(db, PRINCIPAL, SOURCE)
    state["snapshot"] = snapshot()
    memory.source = None
    with pytest.raises(o.ObjectListFailure):
        await o.list_objects(db, PRINCIPAL, SOURCE)
    memory.source = {"type": "postgresql", "config_version": 2}
    with pytest.raises(o.ObjectListFailure):
        await o.list_objects(db, PRINCIPAL, SOURCE)
    memory.source["config_version"] = 1
    memory.discovery["truncated"] = True
    with pytest.raises(o.ObjectListFailure):
        await o.list_objects(db, PRINCIPAL, SOURCE)
    memory.discovery["truncated"] = False
    memory.objects *= 2501
    with pytest.raises(o.ObjectListFailure):
        await o.list_objects(db, PRINCIPAL, SOURCE)
    memory.objects = memory.objects[:2]
    memory.columns *= 2501
    with pytest.raises(o.ObjectListFailure, match="validation_failed"):
        await o.list_objects(db, PRINCIPAL, SOURCE, include_columns=True)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-07")
async def test_registered_aliases_and_unknown_views_fail_closed(harness: Any) -> None:
    memory, _, _ = harness
    memory.registered()
    tx = cast(Tx, memory)
    snap = snapshot()
    key = ("public", "orders")
    projection = (await o._projections(tx, PRINCIPAL, snap, SOURCE, 1, OBSERVED))[key]
    assert projection is not None and projection.columns == frozenset({"id"})
    legacy = memory.datasets[0]["physical"]
    memory.datasets[0]["physical"] = {"schema": "public", "table": "orders"}
    assert (await o._projections(tx, PRINCIPAL, snap, SOURCE, 1, OBSERVED))[key] is None
    memory.datasets[0]["physical"] = legacy
    assert (await o._projections(tx, PRINCIPAL, snap, SOURCE, 2, OBSERVED))[key] is None
    # Unknown registration identity, hidden alias or no matching current dataset
    # cannot be re-exposed by another visible alias.
    memory.datasets.append(dict(memory.datasets[0], id=SECOND))
    assert (await o._projections(tx, PRINCIPAL, snap, SOURCE, 1, OBSERVED))[key] is None
    memory.datasets.reverse()
    assert (await o._projections(tx, PRINCIPAL, snap, SOURCE, 1, OBSERVED))[key] is None
    memory.datasets = memory.datasets[1:]
    memory.datasets[0]["required_filters"] = ["id"]
    projection = (await o._projections(tx, PRINCIPAL, snap, SOURCE, 1, OBSERVED))[key]
    assert projection is not None and not projection.estimates
    memory.datasets[0]["origin"] = "view_sql"
    with pytest.raises(o.ObjectListFailure):
        await o._projections(tx, PRINCIPAL, snap, SOURCE, 1, OBSERVED)
    memory.datasets[0]["origin"] = "table"
    memory.datasets[0]["schema_name"] = None
    with pytest.raises(o.ObjectListFailure):
        await o._projections(tx, PRINCIPAL, snap, SOURCE, 1, OBSERVED)
    memory.datasets[0]["schema_name"] = "public"
    memory.dataset_columns *= 50001
    with pytest.raises(o.ObjectListFailure):
        await o._projections(tx, PRINCIPAL, snap, SOURCE, 1, OBSERVED)


@pytest.mark.security
@pytest.mark.req("06:C-07")
def test_safe_diff_never_contains_removed_or_unproven_names() -> None:
    assert o._visible_diff(None, {}, True) == {}
    visible = {("public", "x"): o.Projection(None, True)}
    value = {
        "complete": False,
        "tables_added": [["public", "x"], ["private", "secret"], [[], 1]],
        "tables_removed": [["private", "removed"]],
        "columns_changed": [
            {
                "schema": "public",
                "table": "x",
                "columns_removed": ["gone"],
                "types_changed": ["id"],
            },
            {"schema": "hidden", "table": "x", "types_changed": ["secret"]},
            "bad",
        ],
    }
    assert o._visible_diff(value, visible, False) == {"complete": False}
    assert o._visible_diff(value, visible, True) == {"complete": False}
    value["complete"] = True
    assert o._visible_diff(value, visible, True) == {
        "complete": True,
        "tables_added": [["public", "x"]],
        "columns_changed": [{"schema": "public", "table": "x", "types_changed": ["id"]}],
    }


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-07")
async def test_object_route_paging_and_error_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import FastAPI, Request

    from datafoundation.api.errors import ApiError
    from datafoundation.connect import source_object_routes as routes

    app = FastAPI()
    app.state.db = object()
    request = Request({"type": "http", "app": app, "state": {"principal": PRINCIPAL}})
    state = {"fail": False}

    async def read(*args: Any, **kwargs: Any) -> dict[str, Any]:
        assert args[1:] == (PRINCIPAL, SOURCE)
        assert kwargs == {
            "q": "abc",
            "kind": "table",
            "include_columns": True,
            "limit": 1,
            "offset": 2,
        }
        if state["fail"]:
            raise o.ObjectListFailure()
        return {"items": [], "total": 0}

    monkeypatch.setattr(routes, "list_objects", read)
    assert await routes.objects(request, SOURCE, "abc", "table", "columns", 1, 2) == {
        "items": [],
        "total": 0,
    }
    state["fail"] = True
    with pytest.raises(ApiError, match="source_not_found"):
        await routes.objects(request, SOURCE, "abc", "table", "columns", 1, 2)
