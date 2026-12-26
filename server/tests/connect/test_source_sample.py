"""Non-live sample policy, fixed SQL, limits, ownership/audit failure injection."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any, cast
from uuid import UUID

import pytest

from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import postgres
from datafoundation.connect import source_sample as s
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.native_identity import DatabaseIdentity, RelationIdentity
from datafoundation.connect.repository import SourceConflict
from datafoundation.policy.decision import ColumnSpec, DatasetSpec, PolicyPrincipal
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Database, Tx
from tests.connect.test_service_unit import CONFIG, NOW, PRINCIPAL, SOURCE, TENANT, USER
from tests.support.env import base_env
from tests.support.source_epoch import legacy_epoch_rows

OBJ, BATCH, DATASET, ID, SECRET_ID = (UUID(int=i) for i in range(10, 15))

SETTINGS = load_settings(base_env(), Role.SERVER)
COLS = (s.SampleColumn('safe"id', "integer", "integer"), s.SampleColumn("bin", "binary", "bytea"))
BOUND = RelationIdentity(DatabaseIdentity("123", 42), 123).bind(1)
PLAN = s.SamplePlan(
    SOURCE,
    OBJ,
    BATCH,
    "generation",
    NOW,
    1,
    "public",
    "orders",
    CONFIG,
    EgressPolicy("single"),
    1,
    1,
    2,
    COLS,
    False,
    BOUND,
)
RESULT = s.SampleResult(COLS, (("1", "<binary 2 bytes>"),))


@pytest.mark.security
@pytest.mark.req("06:C-09")
def test_sample_admission_rate_and_source_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = s.SampleAdmission()
    gate.acquire(PRINCIPAL, PLAN)
    gate.acquire(PRINCIPAL, PLAN)
    with pytest.raises(s.SampleFailure, match="source_busy"):
        gate.acquire(PRINCIPAL, PLAN)
    gate.release(PRINCIPAL, PLAN)
    gate.release(PRINCIPAL, PLAN)
    assert gate.active == 0 and not gate.by_source
    monkeypatch.setattr(time, "monotonic", lambda: 100.0)
    gate.rates[(TENANT, USER)] = deque([100.0] * 60)
    with pytest.raises(s.SampleFailure, match="too_many_requests"):
        gate.acquire(PRINCIPAL, PLAN)
    monkeypatch.setattr(time, "monotonic", lambda: 161.0)
    gate.acquire(PRINCIPAL, PLAN)
    assert gate.active == 1
    gate.release(PRINCIPAL, PLAN)
    gate.rates = {(TENANT, UUID(int=i)): deque([161.0]) for i in range(100, 10100)}
    with pytest.raises(s.SampleFailure, match="source_busy"):
        gate.acquire(PRINCIPAL, PLAN)
    monkeypatch.setattr(time, "monotonic", lambda: 222.0)
    gate.acquire(PRINCIPAL, PLAN)
    assert len(gate.rates) == 1
    gate.release(PRINCIPAL, PLAN)


@pytest.mark.security
@pytest.mark.req("06:C-09")
def test_fixed_expression_identifier_and_bytea_caps() -> None:
    sql = s._expressions(COLS)
    assert '"safe""id"::pg_catalog.text,200' in sql
    assert 'pg_catalog.octet_length(t."bin")' in sql and "<binary " in sql
    for bad in ("", "x\x00y", "x" * 64):
        with pytest.raises(s.SampleFailure):
            s._ident(bad)


class FakeTx:
    def __init__(self) -> None:
        self.row = {
            "id": SOURCE,
            "type": "postgresql",
            "lifecycle": "enabled",
            "connectivity_status": "ok",
            "config_version": 1,
            "connectivity_config_version": 1,
            "credential_version": 1,
            "allow_actions": False,
            "updated_at": NOW,
            "max_concurrency": 2,
            "config": CONFIG.model_dump_json(),
        }
        self.batch: dict[str, Any] | None = {"id": BATCH, "truncated": False, "config_version": 1}
        self.obj: dict[str, Any] | None = {
            "schema_name": "public",
            "object_name": "orders",
            "object_kind": "table",
            "native_identity": BOUND.json(),
        }
        self.raw = [
            {"name": "safe", "logical_type": "integer", "native_type": "integer"},
            {"name": "unknown", "logical_type": "unknown", "native_type": "USER-DEFINED"},
        ]
        self.datasets: list[dict[str, Any]] = []
        self.columns: list[dict[str, Any]] = []
        self.audit: list[tuple[Any, ...]] = []
        self.fail = False

    async def fetchval(self, sql: str, *args: Any) -> Any:
        return PRINCIPAL.session_id

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        return self.batch if "source_discoveries" in sql else self.obj

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if "FROM df.key_epoch_state" in sql:
            return legacy_epoch_rows(SETTINGS.master_key)
        if "df.datasets" in sql:
            return self.datasets
        if "df.dataset_columns" in sql:
            return self.columns
        if "df.source_discoveries" in sql:
            return []
        if "df.source_object_columns" in sql:
            return self.raw
        return [{"kind": "allow", "host": "db.example", "cidr": None}]

    async def execute(self, sql: str, *args: Any) -> str:
        assert "INSERT INTO df.access_log" in sql
        if self.fail:
            raise RuntimeError("private failure")
        self.audit.append(args)
        return "OK"


def _snapshot() -> Snapshot:
    return Snapshot(
        PolicyPrincipal(
            TENANT, "member", "web", USER, account_role="owner", authz_version=1, policy_version=1
        ),
        (),
        (
            DatasetSpec(
                TENANT,
                DATASET,
                "sales",
                "orders",
                "federated",
                (
                    ColumnSpec(ID, "safe", "safe", "INTEGER", "public"),
                    ColumnSpec(SECRET_ID, "secret", "secret", "VARCHAR", "secret"),
                ),
            ),
        ),
    )


@pytest.fixture
def plan_fixture(monkeypatch: pytest.MonkeyPatch) -> FakeTx:
    tx = FakeTx()

    async def active(*args: Any) -> None:
        return None

    async def snap(*args: Any) -> Snapshot:
        return _snapshot()

    async def source(*args: Any, **kwargs: Any) -> Any:
        return tx.row

    monkeypatch.setattr(s, "_feature", active)
    monkeypatch.setattr(s, "_active", active)
    monkeypatch.setattr(s, "_policy_snapshot", snap)
    monkeypatch.setattr(s, "_row", source)
    return tx


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-09")
async def test_sample_plan_complete_current_exact_identity_and_bounds(plan_fixture: FakeTx) -> None:
    f = plan_fixture
    tx = cast(Tx, f)
    plan = await s._plan(tx, PRINCIPAL, SOURCE, OBJ, SETTINGS)
    assert [col.name for col in plan.columns] == ["safe"]
    f.raw *= 51
    assert (await s._plan(tx, PRINCIPAL, SOURCE, OBJ, SETTINGS)).columns_truncated
    f.raw *= 10
    with pytest.raises(s.SampleFailure):
        await s._plan(tx, PRINCIPAL, SOURCE, OBJ, SETTINGS)
    f.raw = []
    with pytest.raises(s.SampleFailure):
        await s._plan(tx, PRINCIPAL, SOURCE, OBJ, SETTINGS)
    f.row["lifecycle"] = "disabled"
    with pytest.raises(s.SampleFailure):
        await s._plan(tx, PRINCIPAL, SOURCE, OBJ, SETTINGS)
    f.row["lifecycle"] = "enabled"
    assert f.batch is not None and f.obj is not None
    f.batch["truncated"] = True
    with pytest.raises(s.SampleFailure):
        await s._plan(tx, PRINCIPAL, SOURCE, OBJ, SETTINGS)
    f.batch["truncated"] = False
    f.obj["object_kind"] = "view"
    with pytest.raises(s.SampleFailure):
        await s._plan(tx, PRINCIPAL, SOURCE, OBJ, SETTINGS)
    f.obj["object_kind"] = "table"
    f.obj["schema_name"] = "pg_catalog"
    with pytest.raises(s.SampleFailure):
        await s._plan(tx, PRINCIPAL, SOURCE, OBJ, SETTINGS)
    f.obj["schema_name"] = "other"
    with pytest.raises(s.SampleFailure):
        await s._plan(tx, PRINCIPAL, SOURCE, OBJ, SETTINGS)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-09")
async def test_registered_alias_hidden_and_unknown_view_fail_closed(plan_fixture: FakeTx) -> None:
    f = plan_fixture
    tx = cast(Tx, f)
    f.datasets = [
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
            "schema_drift": None,
        }
    ]
    f.columns = [
        dict(
            id=id,
            dataset_id=DATASET,
            name=name,
            source_column="",
            sensitivity=sensitivity,
            removed_at=None,
            sensitivity_pending=False,
            suspected_credential=False,
            is_system=False,
        )
        for id, name, sensitivity in ((ID, "safe", "public"), (SECRET_ID, "secret", "secret"))
    ]
    assert await s._registered_visible(
        tx, PRINCIPAL, _snapshot(), SOURCE, "public", "orders", 1, BOUND
    ) == frozenset({"safe"})
    physical = f.datasets[0]["physical"]
    f.datasets[0]["physical"] = {"schema": "public", "table": "orders"}
    with pytest.raises(s.SampleFailure):
        await s._registered_visible(
            tx, PRINCIPAL, _snapshot(), SOURCE, "public", "orders", 1, BOUND
        )
    f.datasets[0]["physical"] = physical
    f.datasets[0]["schema_drift"] = '{"reason":"source_schema_changed"}'
    with pytest.raises(s.SampleFailure):
        await s._registered_visible(
            tx, PRINCIPAL, _snapshot(), SOURCE, "public", "orders", 1, BOUND
        )
    f.datasets[0]["schema_drift"] = None
    f.columns[0]["removed_at"] = NOW
    assert (
        await s._registered_visible(
            tx, PRINCIPAL, _snapshot(), SOURCE, "public", "orders", 1, BOUND
        )
        == frozenset()
    )
    f.datasets[0]["required_filters"] = ["id"]
    with pytest.raises(s.SampleFailure):
        await s._registered_visible(
            tx, PRINCIPAL, _snapshot(), SOURCE, "public", "orders", 1, BOUND
        )
    f.datasets[0]["required_filters"] = []
    no_query = replace(_snapshot(), principal=replace(_snapshot().principal, account_role="member"))
    with pytest.raises(s.SampleFailure):
        await s._registered_visible(tx, PRINCIPAL, no_query, SOURCE, "public", "orders", 1, BOUND)
    f.datasets[0]["origin"] = "view_sql"
    with pytest.raises(s.SampleFailure):
        await s._registered_visible(
            tx, PRINCIPAL, _snapshot(), SOURCE, "public", "orders", 1, BOUND
        )


class FakeRemote:
    def __init__(self) -> None:
        self.identity = {"relkind": "r", "readable": True, "relation_oid": 123, "row_type_oid": 321}
        self.locked = True
        self.columns: list[dict[str, Any]] = [
            {"column_name": 'safe"id', "data_type": "integer", "udt_name": "int4"},
            {"column_name": "bin", "data_type": "bytea", "udt_name": "bytea"},
        ]
        for row in self.columns:
            row.update(
                udt_schema="pg_catalog",
                domain_name=None,
                attgenerated="",
                numeric_precision=None,
                numeric_scale=None,
            )
        self.values: list[tuple[Any, ...]] = [(123, 321, "1", False, "<binary 2 bytes>", False)]
        self.closed = False
        self.fail = False

    def is_closed(self) -> bool:
        return self.closed

    @asynccontextmanager
    async def transaction(self, *, readonly: bool) -> AsyncIterator[None]:
        assert readonly
        yield

    async def execute(self, sql: str) -> None:
        assert sql == 'LOCK TABLE ONLY "public"."orders" IN ACCESS SHARE MODE'

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        assert args == ("public", "orders")
        return self.identity

    async def fetchval(self, sql: str, *args: Any) -> Any:
        assert sql == s._LOCKED and args == (123,)
        return self.locked

    async def fetch(self, sql: str, *args: Any) -> Any:
        if sql == s._COLUMNS:
            return self.columns
        assert 'LEFT JOIN ONLY "public"."orders" AS t' in sql and "LIMIT $1" in sql
        assert args[:5] == (
            2,
            321,
            123,
            BOUND.relation.database.database_oid,
            BOUND.relation.database.system_identifier,
        )
        if self.fail:
            raise RuntimeError("private marker")
        return self.values


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-09")
async def test_remote_fixed_sql_actual_type_guard_and_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = FakeRemote()

    async def connect(*args: Any, **kwargs: Any) -> FakeRemote:
        assert kwargs == {"statement_timeout": 5}
        return conn

    async def internal(*args: Any) -> None:
        return None

    async def close(*args: Any) -> None:
        conn.closed = True

    monkeypatch.setattr(postgres, "_connect", connect)
    monkeypatch.setattr(postgres, "_deny_internal_database", internal)
    monkeypatch.setattr(postgres, "_close", close)

    async def database(*args: Any) -> DatabaseIdentity:
        return BOUND.relation.database

    monkeypatch.setattr(s, "read_database_identity", database)
    value = await s._remote_sample(PLAN, Secret("synthetic"), 1)
    assert value == RESULT and conn.closed
    conn.identity["relkind"] = "p"
    with pytest.raises(s.SampleFailure):
        await s._remote_sample(PLAN, Secret("synthetic"), 1)
    conn.identity["relkind"] = "r"
    conn.identity["relation_oid"] = 999
    with pytest.raises(s.SampleFailure):
        await s._remote_sample(PLAN, Secret("synthetic"), 1)
    conn.identity["relation_oid"] = 123
    conn.columns[0]["udt_schema"] = "unsafe"
    with pytest.raises(s.SampleFailure):
        await s._remote_sample(PLAN, Secret("synthetic"), 1)
    conn.columns[0]["udt_schema"] = "pg_catalog"
    conn.values = [(123, 321, "x" * 201, False, None, False)]
    with pytest.raises(s.SampleFailure, match="source_unreachable"):
        await s._remote_sample(PLAN, Secret("synthetic"), 1)
    conn.values = [(123, 321, "1", True, None, False), (123, 321, "2", False, None, False)]
    assert (await s._remote_sample(PLAN, Secret("synthetic"), 1)).truncated
    conn.values = [(None, 321, None, False, None, False)]
    assert not (await s._remote_sample(PLAN, Secret("synthetic"), 1)).rows
    for values in (
        [(None, 999, None, False, None, False)],
        [(999, 321, "private", False, None, False)],
        [(None, 321, None, False, None, False), (123, 321, "1", False, None, False)],
    ):
        conn.values = values
        with pytest.raises(s.SampleFailure, match="source_object_not_found"):
            await s._remote_sample(PLAN, Secret("synthetic"), 1)
    conn.locked = False
    with pytest.raises(s.SampleFailure):
        await s._remote_sample(PLAN, Secret("synthetic"), 1)
    conn.locked = True
    conn.fail = True
    with pytest.raises(s.SampleFailure, match="source_unreachable"):
        await s._remote_sample(PLAN, Secret("synthetic"), 1)
    assert conn.closed


class FakeDb:
    def __init__(self, tx: FakeTx) -> None:
        self.tx = tx

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[FakeTx]:
        assert tenant == TENANT
        yield self.tx


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-09")
async def test_sample_audit_commit_and_recheck_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    tx = FakeTx()
    db = cast(Database, FakeDb(tx))
    gate = s.SampleAdmission()
    state = {"plan": PLAN, "change": False, "deny": False}

    async def plan(*args: Any) -> s.SamplePlan:
        if state["deny"]:
            raise SourceConflict("permission_denied")
        return replace(PLAN, policy_version=2) if state["change"] else PLAN

    async def load(*args: Any, **kwargs: Any) -> Secret:
        return Secret("never log")

    async def remote(*args: Any) -> s.SampleResult:
        return RESULT

    monkeypatch.setattr(s, "_plan", plan)
    monkeypatch.setattr(s, "load_password", load)
    monkeypatch.setattr(s, "_remote_sample", remote)
    assert await s.sample_object(db, SETTINGS, gate, PRINCIPAL, SOURCE, OBJ, BATCH, 1) == RESULT
    assert tx.audit[-1][6] == "ok" and tx.audit[-1][9] == 1
    state["deny"] = True
    with pytest.raises(s.SampleFailure, match="source_object_not_found"):
        await s.sample_object(db, SETTINGS, gate, PRINCIPAL, SOURCE, OBJ, BATCH, 1)
    assert tx.audit[-1][6] == "denied" and tx.audit[-1][9] == 0
    state["deny"] = False

    async def changed(*args: Any) -> s.SampleResult:
        state["change"] = True
        return RESULT

    monkeypatch.setattr(s, "_remote_sample", changed)
    with pytest.raises(s.SampleFailure, match="source_object_not_found"):
        await s.sample_object(db, SETTINGS, gate, PRINCIPAL, SOURCE, OBJ, BATCH, 1)
    assert gate.active == 0 and tx.audit[-1][9] == 0
    monkeypatch.setattr(s, "_remote_sample", remote)
    tx.fail = True
    with pytest.raises(s.SampleFailure, match="audit_unavailable"):
        await s.sample_object(db, SETTINGS, gate, PRINCIPAL, SOURCE, OBJ, BATCH, 1)
    with pytest.raises(s.SampleFailure, match="audit_unavailable"):
        await s.sample_object(db, SETTINGS, gate, PRINCIPAL, SOURCE, OBJ, BATCH, 0)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-09")
async def test_sample_route_shared_admission_and_error_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import FastAPI, Request

    from datafoundation.api.errors import ApiError
    from datafoundation.connect import source_sample_routes as routes

    app = FastAPI()
    app.state.db = object()
    app.state.settings = SETTINGS
    request = Request(
        {
            "type": "http",
            "app": app,
            "state": {"principal": PRINCIPAL, "request_id": str(BATCH)},
        }
    )
    gates = []

    async def sample(*args: Any) -> s.SampleResult:
        gates.append(args[2])
        assert args[3:] == (PRINCIPAL, SOURCE, OBJ, BATCH, 1)
        if len(gates) > 1:
            raise s.SampleFailure()
        return RESULT

    monkeypatch.setattr(routes, "sample_object", sample)
    value = await routes.sample(request, SOURCE, OBJ, 1)
    assert value.rows == [["1", "<binary 2 bytes>"]]
    with pytest.raises(ApiError, match="source_object_not_found"):
        await routes.sample(request, SOURCE, OBJ, 1)
    assert gates[0] is gates[1] and isinstance(gates[0], s.SampleAdmission)
