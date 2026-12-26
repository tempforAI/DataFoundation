"""Real locked DuckDB tests for asynchronous cancellation and tenant binding."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from pathlib import Path
from uuid import UUID

import pytest

from datafoundation.engine.async_query import AsyncSnapshotEngine, QueryContext
from datafoundation.engine.cache import CacheLimits, EngineBusy, InstanceCache
from datafoundation.engine.factory import SnapshotSpec
from datafoundation.engine.query import QueryCanceled, QueryTimeout

A = UUID(int=10)
B = UUID(int=11)
Q = UUID(int=20)
LONG_SQL = "SELECT sum(hash(i)) FROM range(100000000000) r(i)"


@pytest.fixture
def cache(tmp_path: Path) -> Iterator[InstanceCache]:
    ext = tmp_path / "extensions"
    ext.mkdir()
    value = InstanceCache(CacheLimits(1024))
    for tenant in (A, B):
        (tmp_path / "files" / str(tenant)).mkdir(parents=True)
        value.activate(SnapshotSpec(tmp_path, ext, tenant), 1)
    yield value
    assert value.close()


async def wait_active(cache: InstanceCache) -> None:
    deadline = time.monotonic() + 3
    while not cache.live_leases and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert cache.live_leases


@pytest.mark.asyncio
@pytest.mark.req("08:S-06")
async def test_cancel_scoped_to_tenant_and_query(cache: InstanceCache) -> None:
    engine = AsyncSnapshotEngine(cache)
    try:
        task = asyncio.create_task(
            engine.query(QueryContext(A, 1, Q), LONG_SQL, max_rows=1, timeout_s=10)
        )
        await wait_active(cache)
        assert not await engine.cancel(B, Q)
        assert not task.done()
        other = await engine.query(QueryContext(B, 1, Q), "SELECT 5", max_rows=1, timeout_s=2)
        assert other.rows == ((5,),)
        with pytest.raises(EngineBusy):
            await engine.query(QueryContext(A, 1, Q), "SELECT 1", max_rows=1, timeout_s=2)
        assert await engine.cancel(A, Q)
        with pytest.raises(QueryCanceled):
            await asyncio.wait_for(task, 2)
        assert not await engine.cancel(A, Q)
        assert engine.active_queries == 0
        result = await engine.query(QueryContext(A, 1, Q), "SELECT 7", max_rows=1, timeout_s=2)
        assert result.rows == ((7,),)
    finally:
        engine.close()


@pytest.mark.asyncio
@pytest.mark.req("08:S-06")
async def test_timeout_and_async_caller_cancel_are_distinct(cache: InstanceCache) -> None:
    engine = AsyncSnapshotEngine(cache)
    try:
        with pytest.raises(QueryTimeout):
            await engine.query(QueryContext(A, 1, Q), LONG_SQL, max_rows=1, timeout_s=0.1)
        task = asyncio.create_task(
            engine.query(QueryContext(A, 1, Q), LONG_SQL, max_rows=1, timeout_s=10)
        )
        await wait_active(cache)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        deadline = time.monotonic() + 3
        while engine.active_queries and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert engine.active_queries == cache.live_leases == 0
    finally:
        engine.close()


@pytest.mark.asyncio
@pytest.mark.req("08:S-07")
async def test_bounded_controller_queue_and_cancel_before_running(cache: InstanceCache) -> None:
    engine = AsyncSnapshotEngine(cache, controller_threads=1, max_pending=2)
    first = asyncio.create_task(
        engine.query(QueryContext(A, 1, Q), LONG_SQL, max_rows=1, timeout_s=10)
    )
    try:
        await wait_active(cache)
        second = asyncio.create_task(
            engine.query(QueryContext(B, 1, Q), LONG_SQL, max_rows=1, timeout_s=10)
        )
        await asyncio.sleep(0)
        assert engine.active_queries == 2
        with pytest.raises(EngineBusy):
            await engine.query(
                QueryContext(A, 1, UUID(int=21)), "SELECT 1", max_rows=1, timeout_s=1
            )
        assert await engine.cancel(B, Q)
        assert await engine.cancel(A, Q)
        for task in (first, second):
            with pytest.raises(QueryCanceled):
                await asyncio.wait_for(task, 2)
        assert engine.active_queries == 0
    finally:
        engine.close()


@pytest.mark.asyncio
@pytest.mark.req("08:S-06")
async def test_timeout_and_cancel_race_have_one_winner(cache: InstanceCache) -> None:
    engine = AsyncSnapshotEngine(cache)
    try:
        for delay in (0.02, 0.1, 0.17):
            task = asyncio.create_task(
                engine.query(QueryContext(A, 1, Q), LONG_SQL, max_rows=1, timeout_s=0.1)
            )
            await wait_active(cache)
            await asyncio.sleep(delay)
            accepted = await engine.cancel(A, Q)
            with pytest.raises(QueryCanceled if accepted else QueryTimeout):
                await asyncio.wait_for(task, 2)
            assert engine.active_queries == 0
            assert cache.live_leases == 0
    finally:
        engine.close()
