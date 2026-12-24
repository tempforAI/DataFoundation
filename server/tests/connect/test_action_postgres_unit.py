from __future__ import annotations

import ipaddress
from typing import Any

import asyncpg
import pytest

from datafoundation.actions.params import ActionFailure
from datafoundation.actions.sql import TableShape, parse_action
from datafoundation.config import Secret
from datafoundation.connect import action_postgres as native
from datafoundation.connect.egress import EgressDenied, EgressPolicy, PinnedTarget
from datafoundation.connect.postgres import ProbeFailure
from datafoundation.connect.source import PostgresConfig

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
        self.count = 1
        self.trigger = False
        self.relkind = "r"
        self.shape = True
        self.executed: list[str] = []

    def transaction(self) -> Tx:
        return self.tx

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        return {"oid": 1, "relkind": self.relkind, "has_triggers": self.trigger}

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        if "pg_attribute" in sql:
            if "pg_index" in sql:
                return [{"attname": "id"}]
            return [{"attname": "id"}, {"attname": "status"}] if self.shape else [{"attname": "id"}]
        if "FOR UPDATE" in sql:
            return [{"id": 1, "status": "old"}]
        return [{"id": 1, "status": "new"}]

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append(sql)
        if sql.startswith("UPDATE"):
            return f"UPDATE {self.count}"
        return "OK"

    async def close(self, timeout: float = 1) -> None:
        self.closed = True

    def terminate(self) -> None:
        self.terminated = True


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch) -> Conn:
    conn = Conn()

    async def open_(*args: Any, **kwargs: Any) -> Conn:
        return conn

    async def verified(*args: Any) -> None:
        pass

    monkeypatch.setattr(native, "_connect", open_)
    monkeypatch.setattr(native, "_deny_internal_database", verified)
    return conn


async def call(
    *, preview: bool, expected: int | None = None, max_rows: int = 2
) -> native.NativeResult:
    return await native.execute_postgres_action(
        CFG,
        Secret("fixture"),
        POLICY,
        PLAN,
        PARAMS,
        preview=preview,
        expected=expected,
        max_rows=max_rows,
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
    assert (await call(preview=True)).status == "failed"
