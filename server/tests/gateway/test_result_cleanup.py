"""Bounded cleanup scheduling and safe failure paths; actual PostgreSQL in live."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast
from uuid import UUID

import pytest

from datafoundation.gateway.result_cleanup import cleanup_expired_results, cleanup_tenant_results
from datafoundation.store import Database, StoreError, Tx

A, B = UUID(int=1), UUID(int=2)


class Sweep:
    def __init__(self, stop: asyncio.Event, *, fail: str = "") -> None:
        self.stop, self.fail = stop, fail
        self.deleted: list[UUID] = []
        self.locked = True

    async def fetch(self, sql: str) -> list[dict[str, UUID]]:
        assert sql == "SELECT id FROM df.list_tenants()"
        if self.fail == "list":
            self.stop.set()
            raise StoreError("synthetic unavailable")
        return [{"id": A}, {"id": B}]

    async def fetchval(self, sql: str, key: str) -> bool:
        assert "pg_try_advisory_xact_lock" in sql and key.startswith("agent_results_cleanup:")
        if self.fail == "tenant" and key.endswith(str(A)):
            raise StoreError("synthetic unavailable")
        return self.locked

    async def execute(self, sql: str, tenant: UUID, batch: int) -> str:
        assert "expires_at<=statement_timestamp()" in sql
        assert "DELETE FROM df.agent_results" in sql and "agent_result_watermarks" not in sql
        assert batch == 5000
        self.deleted.append(tenant)
        if tenant == B:
            self.stop.set()
        return f"DELETE {batch if tenant == A else 1}"

    @asynccontextmanager
    async def platform(self) -> AsyncIterator[Tx]:
        yield cast(Tx, self)

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Tx]:
        del tenant
        yield cast(Tx, self)


@pytest.mark.asyncio
async def test_lock_and_bounded_batch() -> None:
    stop = asyncio.Event()
    source = Sweep(stop)
    db = cast(Database, source)
    source.locked = False
    assert await cleanup_tenant_results(db, A) == 0
    assert source.deleted == []
    source.locked = True
    assert await cleanup_tenant_results(db, A) == 5000
    assert source.deleted == [A]


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure", "expected"), [("", [A, B]), ("list", []), ("tenant", [B])])
async def test_server_sweep_and_failure_isolation(failure: str, expected: list[UUID]) -> None:
    stop = asyncio.Event()
    source = Sweep(stop, fail=failure)
    await cleanup_expired_results(cast(Database, source), stop)
    assert source.deleted == expected


@pytest.mark.asyncio
async def test_stopping_before_sweep_needs_no_database() -> None:
    stop = asyncio.Event()
    stop.set()
    await cleanup_expired_results(cast(Any, None), stop)
