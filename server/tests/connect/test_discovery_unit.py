"""Non-live discovery state/lease contract tests; actual persistence separately live."""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

import pytest

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, Settings
from datafoundation.connect import discovery
from datafoundation.connect.discovery import (
    Shape,
    metadata_diff,
    persist_snapshot,
    register_discovery,
)
from datafoundation.connect.postgres import ColumnInfo, Discovery, ProbeFailure, TableInfo
from datafoundation.connect.source import PostgresConfig
from datafoundation.jobs.errors import JobFailed, JobNotNeeded, LeaseLost
from datafoundation.jobs.queue import Job
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.store import Database, Tx
from tests.support.source_epoch import legacy_epoch_rows

TENANT, SOURCE, BATCH, JOB = (UUID(int=i) for i in range(1, 5))
CONFIG = PostgresConfig(host="8.8.8.8", database="sales", username="reader", sslmode="require")
COL = ColumnInfo("id", 4, "integer", "integer", False)
NEW = Discovery((TableInfo("public", "orders", "r", (COL,)),), False)
SETTINGS = Settings(
    Role.SERVER,
    {
        "DF_DEPLOY_MODE": "single",
        "DF_DB_URL": Secret("postgresql://test@meta.example:5432/test"),
        "DF_DB_ADMIN_URL": Secret("postgresql://test@admin.example:5432/test"),
        "DF_EGRESS_ALLOW": (),
        "DF_MASTER_KEY": Secret(base64.b64encode(bytes(32)).decode()),
        "DF_MASTER_KEY_PREVIOUS": None,
    },
)


class MemoryTx:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.valid = True
        self.previous = True
        self.batch: dict[str, Any] | None = {
            "config_version": 1,
            "lifecycle": "enabled",
            "tested": 1,
            "seq": 2,
            "status": "running",
        }

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        if "FOR UPDATE OF s,d" in sql:
            return self.batch
        if "SELECT id,truncated" in sql:
            return {"id": UUID(int=99), "truncated": False} if self.previous else None
        if "SELECT type,config" in sql:
            return {
                "type": "postgresql",
                "config": CONFIG.model_dump_json(),
                "credential_version": 1,
                # Match the actual source-slot admission and post-wait stamp projection.
                "max_concurrency": 2,
                "updated_at": datetime(2026, 12, 25, tzinfo=UTC),
            }
        if "SELECT id FROM df.sources" in sql:
            return {"id": SOURCE}
        raise AssertionError(sql)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        if "FROM df.tenants" in sql and "FOR UPDATE" in sql:
            assert args == (TENANT,)
            return TENANT
        assert "attempts=$4" in sql and args == (JOB, TENANT, "worker", 1)
        return True if self.valid else None

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, args))
        if "FROM df.key_epoch_state" in sql:
            return legacy_epoch_rows(SETTINGS.master_key)
        if "FROM df.datasets" in sql:
            return []
        if "df.source_objects" in sql:
            return [
                {
                    "schema_name": "public",
                    "object_name": "old",
                    "name": "old_id",
                    "logical_type": "integer",
                }
            ]
        if "df.tenant_egress_rules" in sql:
            return [
                {"kind": "allow", "host": "db.example", "cidr": None},
                {"kind": "restrict", "host": None, "cidr": "8.8.8.0/24"},
            ]
        raise AssertionError(sql)

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((sql, args))
        return "OK"

    async def executemany(self, sql: str, args: list[tuple[Any, ...]]) -> None:
        self.calls.append((sql, tuple(args)))


class MemoryDB:
    def __init__(self, tx: MemoryTx) -> None:
        self.tx = tx

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[MemoryTx]:
        assert tenant == TENANT
        yield self.tx


def context(tx: MemoryTx, payload: dict[str, Any] | None = None) -> JobContext:
    job = Job(
        JOB,
        TENANT,
        "source_discovery",
        SOURCE,
        {"discovery_id": str(BATCH), "config_version": 1} if payload is None else payload,
        1,
        4,
        "worker",
    )
    return JobContext(cast(Database, MemoryDB(tx)), job, SYSTEM_CLOCK)


@pytest.mark.security
@pytest.mark.req("06:C-05")
def test_diff_types_and_partial_avoid_false_deletions() -> None:
    old = {
        ("public", "old"): Shape(()),
        ("public", "x"): Shape((("id", "integer"), ("removed", "string"))),
    }
    new = {
        ("public", "new"): Shape(()),
        ("public", "x"): Shape((("id", "string"), ("added", "integer"))),
    }
    complete = metadata_diff(old, new, partial=False)
    assert complete["tables_removed"] == [("public", "old")]
    assert complete["tables_added"] == [("public", "new")]
    assert complete["columns_changed"] == [
        {
            "schema": "public",
            "table": "x",
            "columns_added": ["added"],
            "columns_removed": ["removed"],
            "types_changed": ["id"],
        }
    ]
    partial = metadata_diff(old, new, partial=True)
    assert not partial["complete"] and not partial["tables_removed"]
    assert partial["columns_changed"][0]["columns_removed"] == []


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-05")
async def test_persist_lease_guard_and_bounded_shapes(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = MemoryTx()
    tx = cast(Tx, fake)
    ctx = context(fake)
    assert await persist_snapshot(tx, ctx, SOURCE, BATCH, 1, NEW) == (1, 1, False)
    inserts = [args for sql, args in fake.calls if "INSERT INTO df.source_object_columns" in sql]
    assert inserts[0][0][0] == TENANT and inserts[0][0][2] == 1
    assert inserts[0][0][3:] == ("id", "integer", "integer", False, "")
    assert any("DELETE FROM df.source_discoveries" in sql for sql, _ in fake.calls)
    fake.previous = False
    monkeypatch.setattr(discovery, "MAX_COLUMNS", 1)
    extra = Discovery(
        (TableInfo("public", "v", "v", (COL,)), TableInfo("public", "other", "r", (COL,))), False
    )
    assert await persist_snapshot(tx, ctx, SOURCE, BATCH, 1, extra) == (1, 1, True)
    fake.valid = False
    with pytest.raises(LeaseLost):
        await persist_snapshot(tx, ctx, SOURCE, BATCH, 1, NEW)
    fake.valid = True
    fake.batch = None
    with pytest.raises(JobNotNeeded):
        await persist_snapshot(tx, ctx, SOURCE, BATCH, 1, NEW)
    fake.batch = {
        "status": "running",
        "config_version": 2,
        "tested": 1,
        "lifecycle": "enabled",
        "seq": 2,
    }
    with pytest.raises(JobNotNeeded, match="changed"):
        await persist_snapshot(tx, ctx, SOURCE, BATCH, 1, NEW)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-05")
async def test_registry_invalid_stale_and_failed_probe_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = MemoryTx()
    registry = Registry()
    register_discovery(registry, SETTINGS)
    entry = registry.get("source_discovery")
    assert entry is not None

    async def password(*args: Any, **kwargs: Any) -> Secret:
        return Secret("synthetic")

    async def success(*args: Any) -> Discovery:
        return NEW

    monkeypatch.setattr(discovery, "load_password", password)
    monkeypatch.setattr(discovery, "discover_postgres", success)
    assert await entry.handler(context(fake)) == {
        "object_count": 1,
        "column_count": 1,
        "truncated": False,
    }
    with pytest.raises(JobFailed, match="invalid_discovery_job"):
        await entry.handler(context(fake, {}))
    fake.batch = {
        "status": "running",
        "config_version": 2,
        "tested": 1,
        "lifecycle": "enabled",
        "seq": 2,
    }
    with pytest.raises(JobNotNeeded):
        await entry.handler(context(fake))
    assert any("configuration_changed" in args for _, args in fake.calls)
    fake.batch["config_version"] = 1

    async def failure(*args: Any) -> Discovery:
        raise ProbeFailure("auth_failed")

    monkeypatch.setattr(discovery, "discover_postgres", failure)
    with pytest.raises(JobFailed, match="auth_failed"):
        await entry.handler(context(fake))
    assert any("auth_failed" in args for _, args in fake.calls)


@pytest.mark.security
@pytest.mark.req("06:C-07")
def test_primary_key_change_only_complete() -> None:
    a = {("public", "orders"): Shape((("id", "integer"), ("note", "string")), ("id",))}
    b = {("public", "orders"): Shape((("id", "integer"), ("note", "string")), ("note", "id"))}
    assert metadata_diff(a, b, partial=False)["columns_changed"][0]["primary_key_changed"]
    assert not metadata_diff(a, b, partial=True)["columns_changed"]


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-07")
async def test_invalid_primary_key_or_estimate_rejected() -> None:
    fake = MemoryTx()
    tx = cast(Tx, fake)
    ctx = context(fake)
    for table in (
        TableInfo("public", "orders", "r", (COL,), ("id", "id")),
        TableInfo("public", "orders", "r", (COL,), ("hidden",)),
        TableInfo("public", "orders", "r", (COL,), row_estimate=-1),
    ):
        with pytest.raises(JobFailed, match="invalid_discovery_shape"):
            await persist_snapshot(tx, ctx, SOURCE, BATCH, 1, Discovery((table,), False))
