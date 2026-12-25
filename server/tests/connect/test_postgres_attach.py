"""Typed PG attachment validation unit/failure injection; real scanner proof separately live."""

from __future__ import annotations

import ipaddress
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from typing import Any, cast
from uuid import UUID

import asyncpg
import duckdb
import pytest

from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import postgres_attach as a
from datafoundation.connect.credentials import CredentialEpoch
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.native_identity import (
    DB_IDENTITY_SQL,
    DatabaseIdentity,
    RelationIdentity,
)
from datafoundation.connect.source import PostgresConfig
from datafoundation.store import Database
from tests.connect.test_service_unit import NOW, SOURCE, TENANT
from tests.support.env import base_env
from tests.support.source_epoch import legacy_epoch_rows

DATASET, BATCH, OBJ = (UUID(int=i) for i in range(20, 23))
SETTINGS = load_settings(base_env(), Role.SERVER)
CONFIG = PostgresConfig(host="8.8.8.8", database="sales", username="reader", sslmode="disable")
TARGET = PinnedTarget("8.8.8.8", ipaddress.ip_address("8.8.8.8"), 5432)
IDENTITY = a._Identity("sales", "reader", "8.8.8.8", 5432, "on", 160002)
COLUMN = a.BindColumn("id", "integer", "integer", "INTEGER")
BOUND = RelationIdentity(DatabaseIdentity("123", 42), 123).bind(1)
BINDING = a._Binding(
    TENANT,
    SOURCE,
    DATASET,
    1,
    1,
    NOW,
    NOW,
    BATCH,
    BATCH,
    BOUND,
    "orders",
    "src_sales",
    CONFIG,
    EgressPolicy("single"),
    2,
    30,
    (COLUMN,),
    None,
    CredentialEpoch("legacy_unverified", 1, 1, 1, None),
)
RAW = [("id", "integer", "int4", "pg_catalog", None, 32, 0, "")]


class Memory:
    def __init__(self) -> None:
        self.row: dict[str, Any] | None = {
            "key": "sales",
            "config": CONFIG.model_dump_json(),
            "config_version": 1,
            "credential_version": 1,
            "source_stamp": NOW,
            "dataset_stamp": NOW,
            "max_concurrency": 2,
            "query_timeout_seconds": 30,
            "physical": json.dumps(
                {
                    "schema": "public",
                    "table": "orders",
                    "config_version": 1,
                    "discovery_id": str(BATCH),
                    "native_identity": BOUND.json(),
                }
            ),
        }
        self.latest: dict[str, Any] | None = {"id": BATCH, "config_version": 1, "truncated": False}
        self.original: dict[str, Any] | None = {
            "source_id": SOURCE,
            "config_version": 1,
            "status": "succeeded",
            "truncated": False,
        }
        self.obj: dict[str, Any] | None = {"id": OBJ, "native_identity": BOUND.json()}
        self.source_cols = [{"name": "id", "native_type": "integer", "logical_type": "integer"}]
        self.registered = [
            {"name": "id", "source_column": "", "logical_type": "integer", "engine_type": "INTEGER"}
        ]
        self.rules: list[dict[str, Any]] = []

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Memory]:
        assert tenant == TENANT
        yield self

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        if "FROM df.sources" in sql:
            return self.row
        if "status='succeeded'" in sql:
            return self.latest
        if "SELECT source_id" in sql:
            return self.original
        return self.obj

    async def fetch(self, sql: str, *args: Any) -> Any:
        if "FROM df.key_epoch_state" in sql:
            return legacy_epoch_rows(SETTINGS.master_key)
        if "df.source_object_columns" in sql:
            return self.source_cols
        if "df.dataset_columns" in sql:
            return self.registered
        return self.rules

    async def fetchval(self, sql: str, *args: Any) -> Any:
        return NOW


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-14")
async def test_binding_legacy_generation_current_objects_and_actual_type() -> None:
    mem = Memory()
    db = cast(Database, mem)
    binding, secret, _ = await a._binding(db, SETTINGS, TENANT, SOURCE, 1, DATASET)
    assert binding.columns == (COLUMN,) and secret is None

    async def reject() -> None:
        with pytest.raises(a.AttachUnavailable):
            await a._binding(db, SETTINGS, TENANT, SOURCE, 1, DATASET)

    assert mem.row is not None and mem.latest is not None and mem.original is not None
    old = mem.row["physical"]
    mem.row["physical"] = json.dumps({"schema": "public", "table": "orders"})
    await reject()
    mem.row["physical"] = old
    mem.latest["truncated"] = True
    await reject()
    mem.latest["truncated"] = False
    mem.original["source_id"] = UUID(int=99)
    await reject()
    mem.original["source_id"] = SOURCE
    mem.obj = None
    await reject()
    mem.obj = {"id": OBJ, "native_identity": BOUND.json()}
    mem.source_cols[0]["native_type"] = "USER-DEFINED"
    await reject()
    mem.source_cols[0]["native_type"] = "integer"
    mem.registered *= 2
    await reject()
    mem.registered = mem.registered[:1]
    mem.registered = []
    await reject()
    mem.row = None
    await reject()
    with pytest.raises(a.AttachUnavailable):
        await a._binding(db, SETTINGS, TENANT, SOURCE, 0, DATASET)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-15")
async def test_preparation_one_shot_expiry_current_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    mem = Memory()
    db = cast(Database, mem)
    secret = Secret("synthetic")

    async def load(*args: Any, **kwargs: Any) -> Secret:
        return secret

    async def pin(*args: Any) -> PinnedTarget:
        return TARGET

    async def preflight(*args: Any) -> tuple[a._Identity, int]:
        return IDENTITY, 123

    monkeypatch.setattr(a, "load_password", load)
    monkeypatch.setattr(a, "pin_target", pin)
    monkeypatch.setattr(a, "_preflight", preflight)
    prepared = await a.prepare_postgres(db, SETTINGS, TENANT, SOURCE, 1, DATASET)
    assert "synthetic" not in repr(prepared) and prepared.table_oid == 123
    await a.verify_prepared_current(db, SETTINGS, prepared)
    assert prepared._password.take() == secret
    with pytest.raises(a.AttachUnavailable):
        prepared._password.take()
    prepared = await a.prepare_postgres(db, SETTINGS, TENANT, SOURCE, 1, DATASET)
    assert mem.row is not None
    mem.row["source_stamp"] = NOW + timedelta(seconds=1)
    with pytest.raises(a.AttachUnavailable):
        await a.verify_prepared_current(db, SETTINGS, prepared)
    assert prepared._password._secret is None
    mem.rules = [{"kind": "allow", "host": "8.8.8.8", "cidr": None, "expires_at": NOW}]
    with pytest.raises(a.AttachUnavailable):
        await a.prepare_postgres(db, SETTINGS, TENANT, SOURCE, 1, DATASET)
    mem.rules = []
    prepared = await a.prepare_postgres(db, SETTINGS, TENANT, SOURCE, 1, DATASET)
    with pytest.raises(a.AttachUnavailable):
        await a.verify_prepared_current(db, SETTINGS, replace(prepared, expires=0))


@pytest.mark.security
@pytest.mark.req("06:C-14")
def test_native_identity_and_physical_column_proof() -> None:
    row = ("sales", "reader", "8.8.8.8", 5432, "on", 160002)
    assert a._identity(row, BINDING, TARGET) == IDENTITY
    for bad in (
        None,
        ("wrong",),
        ("sales", "reader", "8.8.4.4", 5432, "on", 160002),
        ("sales", "reader", "8.8.8.8", 5432, "off", 160002),
    ):
        with pytest.raises(a.AttachUnavailable):
            a._identity(bad, BINDING, TARGET)
    assert a._table_identity((123, "r", True), RAW, (COLUMN,)) == 123
    for relation, columns in (
        (None, RAW),
        ((123, "v", True), RAW),
        ((123, "r", True), []),
        ((123, "r", True), RAW * 1001),
    ):
        with pytest.raises(a.AttachUnavailable):
            a._table_identity(relation, columns, (COLUMN,))


class Native:
    def __init__(self) -> None:
        self.query = ""
        self.settings = (False, True, False, False, False, False, False)
        self.extension = ("8b9d0bbe8d",)
        self.logging = (0,)
        self.described = [("id", "INTEGER")]

    def execute(self, sql: str) -> Native:
        self.query = sql
        return self

    def fetchone(self) -> Any:
        if "lock_configuration" in self.query:
            return self.settings
        if "extension_version" in self.query:
            return self.extension
        return self.logging

    def fetchall(self) -> Any:
        return self.described


@pytest.mark.security
@pytest.mark.req("06:C-14")
def test_native_prelock_settings_identity_and_one_shot(monkeypatch: pytest.MonkeyPatch) -> None:
    native = Native()
    con = cast(duckdb.DuckDBPyConnection, native)
    state = {"oid": 123}

    def query(con: Any, alias: str, sql: str) -> list[Any]:
        if sql == a._IDENTITY:
            return [("sales", "reader", "8.8.8.8", 5432, "on", 160002)]
        if sql == DB_IDENTITY_SQL:
            return [("123", 42)]
        if "information_schema.columns" in sql:
            return RAW
        if "pg_class" in sql:
            return [(state["oid"], "r", True)]
        raise AssertionError("unexpected synthetic query")

    monkeypatch.setattr(a, "_native", query)
    monkeypatch.setattr(a, "_native_fingerprint", lambda *args: None)

    def prepared() -> a.PreparedPostgres:
        return a.PreparedPostgres(
            BINDING, TARGET, IDENTITY, 123, time.monotonic() + 30, a._OneUse(Secret("synthetic"))
        )

    handle = prepared()
    a.attach_prepared(con, TENANT, handle)
    assert handle._password._secret is None
    with pytest.raises(a.AttachUnavailable):
        a.attach_prepared(con, TENANT, handle)
    for key, bad in (
        ("settings", (True, False, False, False, False, False, False)),
        ("extension", ("wrong",)),
        ("logging", (1,)),
    ):
        old = getattr(native, key)
        setattr(native, key, bad)
        with pytest.raises(a.AttachUnavailable):
            a.attach_prepared(con, TENANT, prepared())
        setattr(native, key, old)
    state["oid"] = 456
    with pytest.raises(a.AttachUnavailable):
        a.attach_prepared(con, TENANT, prepared())
    state["oid"] = 123
    native.described = [("id", "VARCHAR")]
    with pytest.raises(a.AttachUnavailable):
        a.attach_prepared(con, TENANT, prepared())
    with pytest.raises(a.AttachUnavailable):
        a.attach_prepared(con, UUID(int=999), prepared())


@pytest.mark.security
@pytest.mark.req("06:C-44")
def test_native_fixed_marker_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    state: dict[str, Any] = {
        "blocked": False,
        "rows": [("public", "r", True, True)],
        "signature": False,
    }

    def query(con: Any, alias: str, sql: str) -> list[Any]:
        if "schema_migrations" in sql and "pg_attribute" in sql:
            rows = state["rows"]
            assert isinstance(rows, list)
            return rows
        if "WHERE version" in sql:
            return [(state["signature"],)]
        return [(state["blocked"],)]

    monkeypatch.setattr(a, "_native", query)
    conn = cast(duckdb.DuckDBPyConnection, Native())
    a._native_fingerprint(conn, "src_sales")
    state["signature"] = True
    with pytest.raises(a.AttachUnavailable):
        a._native_fingerprint(conn, "src_sales")
    state["signature"] = False
    state["rows"] = [("public", "v", True, True)]
    with pytest.raises(a.AttachUnavailable):
        a._native_fingerprint(conn, "src_sales")
    state["rows"] = [("public", "r", True, True)] * 1001
    with pytest.raises(a.AttachUnavailable):
        a._native_fingerprint(conn, "src_sales")
    state["blocked"] = True
    with pytest.raises(a.AttachUnavailable):
        a._native_fingerprint(conn, "src_sales")


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-14")
async def test_asyncpg_preflight_same_pin_readonly_and_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = {"closed": False}

    class Connection:
        def is_closed(self) -> bool:
            return state["closed"]

        @asynccontextmanager
        async def transaction(self, *, readonly: bool) -> AsyncIterator[None]:
            assert readonly
            yield

        async def fetchrow(self, sql: str, *args: Any) -> Any:
            if sql == a._IDENTITY:
                return ("sales", "reader", "8.8.8.8", 5432, "on", 160002)
            assert args == ("public", "orders")
            return (123, "r", True)

        async def fetch(self, sql: str, *args: Any) -> Any:
            assert args == ("public", "orders")
            return RAW

    conn = Connection()

    async def connect(**kwargs: Any) -> Connection:
        assert kwargs["host"] == "8.8.8.8" and kwargs["ssl"] is False
        assert kwargs["server_settings"]["default_transaction_read_only"] == "on"
        return conn

    async def internal(value: Any) -> None:
        assert value is conn

    async def close(value: Any) -> None:
        assert value is conn
        state["closed"] = True

    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(a, "_deny_internal_database", internal)
    monkeypatch.setattr(a, "_close", close)

    async def database(*args: Any) -> DatabaseIdentity:
        return BOUND.relation.database

    monkeypatch.setattr(a, "read_database_identity", database)
    assert await a._preflight(BINDING, Secret("synthetic"), TARGET) == (IDENTITY, 123)
    assert state["closed"]
