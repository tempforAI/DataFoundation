from __future__ import annotations

import asyncio
import ipaddress
from typing import Any
from uuid import UUID

import asyncpg
import pytest

from datafoundation.actions.params import ActionFailure
from datafoundation.actions.sql import Plan, TableShape, parse_action
from datafoundation.config import Secret
from datafoundation.connect import action_postgres as native
from datafoundation.connect.egress import EgressDenied, EgressPolicy, PinnedTarget
from datafoundation.connect.native_identity import DatabaseIdentity, RelationIdentity
from datafoundation.connect.postgres import ProbeFailure
from datafoundation.connect.source import PostgresConfig
from datafoundation.connect.source_slots import SourceLease, SourceSlots

CFG = PostgresConfig(host="fixture.test", database="orders", username="writer", sslmode="disable")
POLICY = EgressPolicy("single")
SHAPE = TableShape("sales", "orders", frozenset({"id", "status"}), ("id",))
PLAN = parse_action(
    "UPDATE sales.orders SET status=:status WHERE id=:id",
    "postgresql",
    "sales.orders",
    SHAPE,
    {"properties": {"status": {"type": "string"}, "id": {"type": "integer"}}},
)
PARAMS = {"status": "new", "id": 1}
IDENTITY = RelationIdentity(DatabaseIdentity("123", 1), 1).bind(1)


class Tx:
    def __init__(self) -> None:
        self.started = False
        self.rolled = False
        self.committed = False
        self.commit_fail = False
        self.rollback_fail = False

    async def start(self) -> None:
        self.started = True

    async def rollback(self) -> None:
        if self.rollback_fail:
            raise OSError("fixture")
        self.rolled = True

    async def commit(self) -> None:
        if self.commit_fail:
            raise OSError("fixture")
        self.committed = True


class Conn:
    def __init__(self) -> None:
        self.tx = Tx()
        self.closed = False
        self.terminated = False
        self.close_unconfirmed = False
        self.close_cancel = False
        self.count = 1
        self.trigger = False
        self.inheritance = False
        self.rules = False
        self.cascade = False
        self.relkind = "r"
        self.semantic_flag: str | None = None
        self.unsafe_column: str | None = None
        self.default_present = False
        self.identity_column = ""
        self.oid = 1
        self.event_trigger = False
        self.view_flag: str | None = None
        self.shape = True
        self.executed: list[str] = []

    def transaction(self) -> Tx:
        return self.tx

    async def fetchval(self, sql: str, *args: Any) -> Any:
        assert "pg_event_trigger" in sql
        return self.event_trigger

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        if "pg_my_temp_schema" in sql:
            evidence = {
                "oid": 99,
                "relkind": "v",
                "relpersistence": "t",
                "same_owner": True,
                "reloptions": ["security_invoker=true"],
                "updatable": True,
                "rules": 1,
                "returns": 1,
                "triggers": 0,
                "dependencies": [self.oid],
                "columns": ["id", "status"],
            }
            if self.view_flag:
                evidence[self.view_flag] = {
                    "relkind": "r",
                    "relpersistence": "p",
                    "same_owner": False,
                    "reloptions": [],
                    "updatable": False,
                    "rules": 2,
                    "returns": 0,
                    "triggers": 1,
                    "dependencies": [999],
                    "columns": ["id"],
                }[self.view_flag]
            return evidence
        return {
            "oid": self.oid,
            "relkind": self.relkind,
            "has_triggers": self.trigger,
            "has_inheritance": self.inheritance,
            "has_rules": self.rules,
            "has_cascade": self.cascade,
            "ordinary_heap": self.semantic_flag != "ordinary_heap",
            "has_row_policy": self.semantic_flag == "has_row_policy",
            "has_expression_constraint": self.semantic_flag == "has_expression_constraint",
            "has_unsafe_index": self.semantic_flag == "has_unsafe_index",
            "has_unsafe_fk": self.semantic_flag == "has_unsafe_fk",
        }

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if "pg_attribute" in sql:
            if "pg_index" in sql:
                return [{"attname": "id"}]
            fields = []
            for name, pg_type, oid in (("id", "int4", 23), ("status", "text", 25)):
                if name != "id" and not self.shape:
                    break
                row = {
                    "attname": name,
                    "type_oid": oid,
                    "typname": pg_type,
                    "typtype": "b",
                    "type_schema": "pg_catalog",
                    "attgenerated": "",
                    "attidentity": "",
                    "atthasdef": False,
                }
                if name == "status":
                    row["atthasdef"] = self.default_present
                    row["attidentity"] = self.identity_column
                    if self.unsafe_column:
                        row[self.unsafe_column] = (
                            16384 if self.unsafe_column == "type_oid" else "unsafe"
                        )
                fields.append(row)
            return fields
        if "FOR UPDATE" in sql:
            return [{"id": 1, "status": "old"}]
        return [{"id": 1, "status": "new"}]

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append(sql)
        if sql.startswith("UPDATE"):
            return f"UPDATE {self.count}"
        if sql.startswith("INSERT"):
            return f"INSERT 0 {self.count}"
        if sql.startswith("DELETE"):
            return f"DELETE {self.count}"
        return "OK"

    async def close(self, timeout: float = 1) -> None:
        if self.close_cancel:
            raise asyncio.CancelledError
        self.closed = not self.close_unconfirmed

    def is_closed(self) -> bool:
        return self.closed

    def terminate(self) -> None:
        self.terminated = True
        self.closed = True


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch) -> Conn:
    conn = Conn()

    async def open_(*args: Any, **kwargs: Any) -> Conn:
        return conn

    async def verified(*args: Any) -> None:
        pass

    async def identity(*args: Any) -> DatabaseIdentity:
        return IDENTITY.relation.database

    monkeypatch.setattr(native, "read_database_identity", identity)
    monkeypatch.setattr(native, "_connect", open_)
    monkeypatch.setattr(native, "_deny_internal_database", verified)
    return conn


async def call(
    *,
    preview: bool,
    expected: int | None = None,
    max_rows: int = 2,
    plan: Plan = PLAN,
    lease: SourceLease | None = None,
    authorize: Any = None,
) -> native.NativeResult:
    return await native.execute_postgres_action(
        CFG,
        Secret("fixture"),
        POLICY,
        plan,
        PARAMS,
        preview=preview,
        expected=expected,
        max_rows=max_rows,
        expected_identity=IDENTITY,
        source_lease=lease,
        authorize=authorize,
    )


@pytest.mark.req("06:C-32")
@pytest.mark.asyncio
async def test_preview_stale_exact_commit(setup: Conn) -> None:
    result = await call(preview=True)
    assert result.affected == 1 and result.preview_rows == (
        {"id": 1, "status": {"before": "old", "after": "new"}},
    )
    assert setup.tx.rolled and not setup.tx.committed and setup.closed
    setup.tx = Tx()
    assert (await call(preview=False, expected=2)).code == "action_preview_stale"
    assert setup.tx.rolled and not setup.tx.committed
    setup.tx = Tx()
    assert (await call(preview=False, expected=1)).status == "succeeded"
    assert setup.tx.committed and not setup.tx.rolled


@pytest.mark.security
@pytest.mark.req("06:C-33")
@pytest.mark.asyncio
async def test_failure_and_ambiguous_commit(setup: Conn) -> None:
    setup.count = 0
    assert (await call(preview=True)).code == "action_no_rows_matched"
    setup.count = 3
    setup.tx = Tx()
    assert (await call(preview=True, max_rows=2)).code == "action_too_many_rows"
    setup.count = 1
    setup.tx = Tx()
    setup.tx.commit_fail = True
    result = await call(preview=False, expected=1)
    assert (
        result.status == "unknown"
        and result.code == "action_outcome_unknown"
        and not setup.tx.rolled
    )
    setup.tx = Tx()
    setup.trigger = True
    assert (await call(preview=True)).code == "action_sql_forbidden"
    setup.trigger = False
    setup.inheritance = True
    before = len([sql for sql in setup.executed if sql.startswith("UPDATE")])
    assert (await call(preview=True)).code == "action_sql_forbidden"
    assert len([sql for sql in setup.executed if sql.startswith("UPDATE")]) == before
    assert any("IN SHARE ROW EXCLUSIVE MODE" in sql for sql in setup.executed)
    setup.inheritance = False
    for attr in ("rules", "cascade"):
        setattr(setup, attr, True)
        assert (await call(preview=False, expected=1)).code == "action_sql_forbidden"
        assert len([sql for sql in setup.executed if sql.startswith("UPDATE")]) == before
        setattr(setup, attr, False)
    for flag in (
        "ordinary_heap",
        "has_row_policy",
        "has_expression_constraint",
        "has_unsafe_index",
        "has_unsafe_fk",
    ):
        setup.semantic_flag = flag
        assert (await call(preview=True)).code == "action_sql_forbidden"
    setup.semantic_flag = None
    for column in ("type_schema", "type_oid", "typname", "typtype", "attgenerated", "attidentity"):
        setup.unsafe_column = column
        assert (await call(preview=True)).code == "action_sql_forbidden"
    setup.unsafe_column = None
    setup.shape = False
    assert (await call(preview=True)).code == "action_sql_forbidden"
    setup.tx = Tx()
    setup.tx.rollback_fail = True
    assert (await call(preview=True)).status == "failed" and setup.terminated
    with pytest.raises(ActionFailure):
        await call(preview=False, expected=None)
    with pytest.raises(ActionFailure):
        native._count("SELECT 1")
    with pytest.raises(ActionFailure):
        native._quote("unsafe;")
    assert await native._after(setup, PLAN, []) == []


@pytest.mark.security
@pytest.mark.req("06:C-32")
@pytest.mark.asyncio
async def test_native_identity_and_insert_default_boundaries(setup: Conn) -> None:
    setup.oid = 2
    assert (await call(preview=True)).code == "action_changed"
    assert not any(sql.startswith("UPDATE") for sql in setup.executed)
    setup.oid = 1
    schema = {"properties": {"id": {"type": "integer"}, "status": {"type": "string"}}}
    omitted = parse_action(
        "INSERT INTO sales.orders (id) VALUES (:id)",
        "postgresql",
        "sales.orders",
        SHAPE,
        schema,
    )
    explicit = parse_action(
        "INSERT INTO sales.orders (id,status) VALUES (:id,:status)",
        "postgresql",
        "sales.orders",
        SHAPE,
        schema,
    )
    setup.default_present = True
    assert (await call(preview=True, plan=omitted)).code == "action_sql_forbidden"
    assert not any(sql.startswith("INSERT") for sql in setup.executed)
    assert (await call(preview=True, plan=explicit)).status == "succeeded"
    assert (await call(preview=True)).status == "succeeded"
    setup.default_present = False
    setup.identity_column = "d"
    assert (await call(preview=True, plan=omitted)).code == "action_sql_forbidden"
    assert (await call(preview=True, plan=explicit)).status == "succeeded"
    setup.identity_column = "a"
    assert (await call(preview=True, plan=explicit)).code == "action_sql_forbidden"
    setup.identity_column = ""
    assert (await call(preview=True, plan=omitted)).status == "succeeded"


@pytest.mark.security
@pytest.mark.asyncio
async def test_unbound_temp_view_and_event_trigger_never_dispatch(setup: Conn) -> None:
    setup.event_trigger = True
    denied = await call(preview=True)
    assert denied.code == "action_sql_forbidden"
    assert not any("CREATE TEMP VIEW" in sql or sql.startswith("UPDATE") for sql in setup.executed)
    setup.event_trigger = False
    for flag in (
        "relkind",
        "relpersistence",
        "same_owner",
        "reloptions",
        "updatable",
        "rules",
        "returns",
        "triggers",
        "dependencies",
        "columns",
    ):
        setup.view_flag = flag
        result = await call(preview=False, expected=1)
        assert result.code == "action_changed"
        assert not any(sql.startswith("UPDATE") for sql in setup.executed)
    setup.view_flag = None
    assert (await call(preview=False, expected=1)).status == "succeeded"
    statements = [sql for sql in setup.executed if sql.startswith("UPDATE")]
    assert len(statements) == 1 and '"pg_temp"."' in statements[0]
    assert "sales.orders" not in statements[0]
    assert any('FROM ONLY "sales"."orders"' in sql for sql in setup.executed)


@pytest.mark.security
@pytest.mark.asyncio
async def test_action_slot_confirmed_close_and_known_commit(setup: Conn) -> None:
    slots = SourceSlots()
    tenant, source = UUID(int=1), UUID(int=2)
    lease = await slots.acquire(tenant, source, 1, timeout_s=0)
    assert (await call(preview=False, expected=1, lease=lease)).status == "succeeded"
    assert setup.tx.committed and setup.closed and slots.active_weight(tenant, source) == 0

    setup.tx = Tx()
    setup.close_unconfirmed = True
    lease = await slots.acquire(tenant, source, 1, timeout_s=0)
    result = await call(preview=False, expected=1, lease=lease)
    assert result.status == "succeeded" and setup.tx.committed
    assert not setup.closed and slots.active_weight(tenant, source) == 1
    # This isolated recording pool is quarantined; no refund after unconfirmed close.
    setup.close_unconfirmed = False
    setup.close_cancel = True
    setup.tx = Tx()
    other = UUID(int=3)
    lease = await slots.acquire(tenant, other, 1, timeout_s=0)
    result = await call(preview=False, expected=1, lease=lease)
    assert result.status == "succeeded" and setup.tx.committed and setup.terminated
    assert slots.active_weight(tenant, other) == 0
    setup.tx = Tx()
    lease = await slots.acquire(tenant, other, 1, timeout_s=0)
    with pytest.raises(asyncio.CancelledError):
        await call(preview=True, lease=lease)
    assert setup.tx.rolled and slots.active_weight(tenant, other) == 0


@pytest.mark.req("06:C-32")
@pytest.mark.asyncio
async def test_connect_pin_and_server_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    async def pin(policy: EgressPolicy, host: str, port: int) -> PinnedTarget:
        return PinnedTarget(host, ipaddress.ip_address("8.8.8.8"), port)

    async def connect(**kwargs: Any) -> str:
        assert (
            kwargs["host"] == "8.8.8.8" and kwargs["server_settings"]["search_path"] == "pg_catalog"
        )
        assert kwargs["server_settings"]["lock_timeout"] == "5000"
        return "connection"

    monkeypatch.setattr(native, "pin_target", pin)
    monkeypatch.setattr(asyncpg, "connect", connect)
    assert await native._connect(CFG, Secret("fixture"), POLICY, 10) == "connection"
    with pytest.raises(ProbeFailure):
        await native._connect(CFG, Secret("fixture"), EgressPolicy("saas"), 10)

    async def blocked(*args: Any, **kwargs: Any) -> None:
        raise EgressDenied("egress_blocked", "fixture")

    monkeypatch.setattr(native, "_connect", blocked)
    slots = SourceSlots()
    tenant, source = UUID(int=11), UUID(int=12)
    lease = await slots.acquire(tenant, source, 1, timeout_s=0)
    assert (await call(preview=True, lease=lease)).status == "failed"
    assert slots.active_weight(tenant, source) == 0


@pytest.mark.security
@pytest.mark.asyncio
async def test_epoch_recheck_before_dml_and_commit(setup: Conn) -> None:
    checks = 0

    async def stale_before_dml() -> None:
        raise ActionFailure("permission_denied")

    before = len([sql for sql in setup.executed if sql.startswith("UPDATE")])
    result = await call(preview=False, expected=1, authorize=stale_before_dml)
    assert result.status == "failed" and result.code == "permission_denied"
    assert setup.tx.rolled and not setup.tx.committed
    assert len([sql for sql in setup.executed if sql.startswith("UPDATE")]) == before

    async def stale_before_commit() -> None:
        nonlocal checks
        checks += 1
        if checks == 2:
            raise ActionFailure("permission_denied")

    setup.tx = Tx()
    result = await call(preview=False, expected=1, authorize=stale_before_commit)
    assert checks == 2 and result.status == "failed" and result.code == "permission_denied"
    assert setup.tx.rolled and not setup.tx.committed
    assert len([sql for sql in setup.executed if sql.startswith("UPDATE")]) == before + 1
