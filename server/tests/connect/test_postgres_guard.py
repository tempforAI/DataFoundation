"""Synthetic failure injection for source guard; true PG/native proof is separate."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from typing import Any, cast

import asyncpg
import pytest

from datafoundation.config import Secret
from datafoundation.connect import postgres_guard as guard
from datafoundation.connect.postgres_attach import (
    _IDENTITY,
    AttachUnavailable,
    PreparedPostgres,
    _OneUse,
)
from datafoundation.connect.source_slots import SourceSlots
from datafoundation.store import Database
from tests.connect.test_postgres_attach import (
    BINDING,
    BOUND,
    COLUMN,
    DATASET,
    IDENTITY,
    RAW,
    SETTINGS,
    TARGET,
)
from tests.connect.test_service_unit import NOW, SOURCE, TENANT


def mount(**kwargs: Any) -> PreparedPostgres:
    return replace(
        PreparedPostgres(
            BINDING,
            TARGET,
            IDENTITY,
            123,
            time.monotonic() + 30,
            _OneUse(Secret("synthetic")),
            effective_timeout_ms=30000,
        ),
        **kwargs,
    )


def test_fixed_source_statement_exact_identity_and_limits() -> None:
    prepared = mount()
    sql = guard._statement(prepared, 321)
    assert 'LEFT JOIN ONLY "public"."orders"' in sql
    assert sql.count('"public"."orders"') == 1
    assert "pg_catalog.pg_typeof(t.*)::oid::bigint=321" in sql
    assert "t.tableoid::bigint=123" in sql
    assert "database_oid=42" in sql and "system_identifier" in sql
    assert "LIMIT 100001" in sql and "<=100000" in sql
    assert "<=1048576" in sql and "<=67108864" in sql
    assert "verified AS MATERIALIZED" in sql and "verified.n>=1" in sql
    assert "WHERE name='statement_timeout' AND unit='ms')=35000" in sql
    assert "synthetic" not in sql
    for rowtype in (0, -1, True, 2**32):
        with pytest.raises(AttachUnavailable):
            guard._statement(prepared, rowtype)
    for binding in (
        replace(BINDING, columns=()),
        replace(BINDING, columns=(COLUMN, replace(COLUMN, name="ID"))),
        replace(BINDING, columns=(replace(COLUMN, name=guard._GUARD_COLUMN),)),
    ):
        with pytest.raises(AttachUnavailable):
            guard._statement(mount(binding=binding), 321)
    with pytest.raises(AttachUnavailable):
        guard._statement(mount(table_oid=999), 321)
    with pytest.raises(AttachUnavailable):
        guard.guarded_relation(cast(Any, "not uuid"))


class Transaction:
    started = False
    rolled_back = False

    async def start(self) -> None:
        self.started = True

    async def rollback(self) -> None:
        self.rolled_back = True


class Conn:
    def __init__(self) -> None:
        self.tr = Transaction()
        self.closed = False
        self.locked = True
        self.reltype = 321
        self.identity = tuple(vars(IDENTITY).values())
        self.lock_sql = ""

    def transaction(self, *, readonly: bool) -> Transaction:
        assert readonly
        return self.tr

    async def execute(self, sql: str) -> None:
        self.lock_sql = sql

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        return self.identity if sql == _IDENTITY else (123, "r", True)

    async def fetch(self, *args: Any) -> Any:
        return RAW

    async def fetchval(self, sql: str, *args: Any) -> Any:
        return self.locked if sql == guard._LOCKED else self.reltype

    def is_closed(self) -> bool:
        return self.closed

    async def close(self, timeout: int = 1) -> None:
        self.closed = True

    def terminate(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_guard_actual_bound_checks_and_closed_state(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = Conn()

    async def no_op(*args: Any) -> None:
        pass

    async def database(*args: Any) -> Any:
        return BOUND.relation.database

    monkeypatch.setattr(guard, "_deny_internal_database", no_op)
    monkeypatch.setattr(guard, "read_database_identity", database)
    assert await guard._verified(conn, mount()) == 321
    conn.locked = False
    with pytest.raises(AttachUnavailable):
        await guard._verified(conn, mount())
    conn.locked = True
    conn.reltype = 0
    with pytest.raises(AttachUnavailable):
        await guard._verified(conn, mount())
    conn.reltype = 321
    receipt = guard.SourceGuard(conn, conn.tr, 321)
    prepared = mount(guard=receipt)
    assert receipt.statement(prepared)
    await receipt.verify(prepared)
    with pytest.raises(AttachUnavailable):
        receipt.statement(mount())
    with pytest.raises(AttachUnavailable):
        await receipt.verify(mount())
    conn.reltype = 999
    with pytest.raises(AttachUnavailable):
        await receipt.verify(prepared)
    await receipt.close()
    await receipt.close()
    assert receipt.closed and conn.tr.rolled_back
    with pytest.raises(AttachUnavailable):
        receipt.statement(prepared)
    with pytest.raises(AttachUnavailable):
        await receipt.verify(prepared)


@pytest.mark.asyncio
async def test_prepare_guarded_rechecks_binding_pin_and_cleans_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = cast(Database, object())
    prepared = mount()
    conn = Conn()
    current = BINDING
    password: Secret | None = Secret("synthetic")
    pin = TARGET
    fail = False

    async def prepare(*args: Any, **kwargs: Any) -> PreparedPostgres:
        if kwargs.get("expected_binding") != prepared.binding:
            prepared.discard()
            raise AttachUnavailable()
        return prepared

    async def binding(*args: Any, **kwargs: Any) -> Any:
        return current, password, NOW

    async def target(*args: Any) -> Any:
        return pin

    async def connect(**kwargs: Any) -> Conn:
        assert (
            kwargs["ssl"] is False
            and kwargs["server_settings"]["default_transaction_read_only"] == "on"
        )
        return conn

    async def verified(*args: Any) -> int:
        if fail:
            raise AttachUnavailable()
        return 321

    async def recheck(*args: Any) -> None:
        pass

    def configure() -> None:
        monkeypatch.setattr(guard, "prepare_postgres", prepare)
        monkeypatch.setattr(guard, "_binding", binding)
        monkeypatch.setattr(guard, "pin_target", target)
        monkeypatch.setattr(asyncpg, "connect", connect)
        monkeypatch.setattr(guard, "_verified", verified)
        monkeypatch.setattr(guard, "verify_prepared_current", recheck)

    configure()
    source_slots = SourceSlots()
    monkeypatch.setattr(guard, "SOURCE_SLOTS", source_slots)
    result = await guard.prepare_guarded(db, SETTINGS, TENANT, SOURCE, 1, DATASET)
    assert result.guard is not None and conn.tr.started
    assert conn.lock_sql == 'LOCK TABLE ONLY "public"."orders" IN ACCESS SHARE MODE'
    await guard.verify_guarded_current(db, SETTINGS, result)
    assert source_slots.active_weight(TENANT, SOURCE) == 2
    await result.guard.close()
    assert source_slots.active_weight(TENANT, SOURCE) == 0
    result.discard()
    with pytest.raises(AttachUnavailable):
        await guard.verify_guarded_current(db, SETTINGS, mount())
    for scenario in ("concurrency", "binding", "password", "pin", "verified"):
        conn = Conn()
        prepared = mount()
        current = BINDING
        password = Secret("synthetic")
        pin = TARGET
        fail = False
        if scenario == "concurrency":
            prepared = mount(binding=replace(BINDING, concurrency=1))
        elif scenario == "binding":
            current = replace(BINDING, version=2)
        elif scenario == "password":
            password = None
        elif scenario == "pin":
            pin = replace(TARGET, port=5433)
        else:
            fail = True
        with pytest.raises(AttachUnavailable):
            await guard.prepare_guarded(db, SETTINGS, TENANT, SOURCE, 1, DATASET)
        assert prepared._password._secret is None
        assert conn.closed is fail
        assert source_slots.active_weight(TENANT, SOURCE) == 0
    conn = Conn()
    prepared = mount()
    current = BINDING
    password = Secret("synthetic")
    pin = TARGET
    fail = False

    async def cancel(*args: Any) -> int:
        raise asyncio.CancelledError()

    monkeypatch.setattr(guard, "_verified", cancel)
    with pytest.raises(asyncio.CancelledError):
        await guard.prepare_guarded(db, SETTINGS, TENANT, SOURCE, 1, DATASET)
    assert conn.closed and prepared._password._secret is None
    assert source_slots.active_weight(TENANT, SOURCE) == 0


def test_guard_fork_rejects_before_event(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    conn = Conn()
    source = guard.SourceGuard(conn, conn.tr, 321)
    original = os.getpid()
    with monkeypatch.context() as patch:
        patch.setattr(os, "getpid", lambda: original + 1)
        with pytest.raises(AttachUnavailable):
            _ = source.closed
        with pytest.raises(AttachUnavailable):
            source.statement(mount(guard=source))


@pytest.mark.asyncio
async def test_final_metadata_transaction_no_credential_and_expiry() -> None:
    from datetime import timedelta

    from datafoundation.connect.postgres_attach import binding_tx, verify_prepared_tx
    from datafoundation.store import Tx
    from tests.connect.test_postgres_attach import Memory

    mem = Memory()
    current, _, _ = await binding_tx(cast(Tx, mem), SETTINGS, TENANT, SOURCE, 1, DATASET, lock=True)
    prepared = mount(binding=current)
    await verify_prepared_tx(cast(Tx, mem), SETTINGS, prepared)
    assert mem.row is not None
    mem.row["source_stamp"] = NOW + timedelta(seconds=1)
    with pytest.raises(AttachUnavailable):
        await verify_prepared_tx(cast(Tx, mem), SETTINGS, prepared)
    with pytest.raises(AttachUnavailable):
        await verify_prepared_tx(cast(Tx, mem), SETTINGS, mount(expires=time.monotonic() - 1))
    prepared.discard()


def test_trusted_effective_source_timeout_and_explicit_fallback() -> None:
    prepared = mount()
    assert guard._effective_ms(prepared, None) == 30000
    assert guard._effective_ms(prepared, 1) == 1000
    assert guard._effective_ms(prepared, 0.5) == 500
    assert guard._effective_ms(prepared, 60) == 30000
    assert guard._effective_ms(mount(binding=replace(BINDING, timeout=3)), 10) == 3000
    receipt = mount(effective_timeout_ms=500)
    assert guard.source_fallback_ms(receipt) == 5500
    assert "WHERE name='statement_timeout' AND unit='ms')=5500" in guard._statement(receipt, 321)
    for duration in (True, 0, -1, float("nan"), float("inf"), 0.0001):
        with pytest.raises(AttachUnavailable):
            guard._effective_ms(prepared, duration)
    for millis in (None, True, 0, 30001):
        with pytest.raises(AttachUnavailable):
            guard.source_fallback_ms(mount(effective_timeout_ms=millis))


@pytest.mark.asyncio
async def test_source_weight_reserved_before_preflight_and_quarantined_unknown_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datafoundation.connect.source_slots import SourceCloseUnconfirmed

    pool = SourceSlots()
    monkeypatch.setattr(guard, "SOURCE_SLOTS", pool)
    db = cast(Database, object())
    initial = replace(BINDING, concurrency=2)
    seen = False

    async def binding(*args: Any, **kwargs: Any) -> Any:
        return initial, None, NOW

    async def unconfirmed(*args: Any, **kwargs: Any) -> PreparedPostgres:
        nonlocal seen
        seen = True
        assert pool.active_weight(TENANT, SOURCE) == 2
        raise SourceCloseUnconfirmed("synthetic unknown preflight close")

    monkeypatch.setattr(guard, "_binding", binding)
    monkeypatch.setattr(guard, "prepare_postgres", unconfirmed)
    held = await pool.acquire(TENANT, SOURCE, 2, weight=2)
    task = asyncio.create_task(guard.prepare_guarded(db, SETTINGS, TENANT, SOURCE, 1, DATASET))
    await asyncio.sleep(0)
    assert not seen and not task.done()
    held.release()
    with pytest.raises(AttachUnavailable):
        await task
    assert seen and pool.active_weight(TENANT, SOURCE) == 2


@pytest.fixture(autouse=True)
def synthetic_plaintext_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    from datafoundation.connect import postgres_tls

    monkeypatch.setattr(
        postgres_tls, "federated_tls_supported", lambda config: config.sslmode == "disable"
    )
