"""One-use engine reserve survives native initialization, cancellation and close."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import duckdb
import pytest

from datafoundation.config import Secret
from datafoundation.connect import postgres_attach as a
from datafoundation.engine import cache as cache_module
from datafoundation.engine.async_query import QueryContext
from datafoundation.engine.cache import EngineBusy
from datafoundation.engine.factory import EngineCleanupFailed, EngineUnavailable
from datafoundation.engine.federated import FederatedRuntime
from tests.connect.test_postgres_attach import BINDING, IDENTITY, TARGET
from tests.connect.test_service_unit import TENANT


def _prepared() -> a.PreparedPostgres:
    return a.PreparedPostgres(
        BINDING, TARGET, IDENTITY, 123, time.monotonic() + 30, a._OneUse(Secret("synthetic"))
    )


@pytest.mark.asyncio
async def test_slot_actual_native_close_keeps_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened = threading.Event()
    closing = threading.Event()
    release = threading.Event()

    # Real DuckDB connection; only the close boundary is held to prove budget timing.
    class CloseBarrier:
        def __init__(self) -> None:
            self.native = duckdb.connect(
                ":memory:", config={"memory_limit": "512MiB", "threads": 2}
            )

        def cursor(self) -> Any:
            return self.native.cursor()

        def close(self) -> None:
            closing.set()
            assert release.wait(10)
            self.native.close()

    def open_native(*args: Any, postgres_mount: a.PreparedPostgres) -> Any:
        postgres_mount.discard()
        connection = CloseBarrier()
        opened.set()
        return connection

    monkeypatch.setattr(cache_module, "open_locked_snapshot", open_native)
    runtime = FederatedRuntime(tmp_path, tmp_path)
    ctx = QueryContext(TENANT, 1, uuid4())
    slot = runtime.claim(ctx)
    with pytest.raises(EngineBusy):
        runtime.claim(QueryContext(uuid4(), 1, uuid4()))
    mount = _prepared()
    try:
        engine = slot.start(mount)
        rows = await engine.query(ctx, "SELECT 42", max_rows=1, timeout_s=2)
        assert rows.rows == ((42,),) and opened.is_set()
        assert mount._password._secret is None
        slot.finish()
        assert await asyncio.to_thread(closing.wait, 3)
        assert slot.cache is not None and slot.cache.live_memory_mib == 512
        with pytest.raises(EngineBusy):
            runtime.claim(QueryContext(TENANT, 2, uuid4()))
        assert runtime.close(0) is False
    finally:
        release.set()
        assert await asyncio.to_thread(runtime.close, 5)
    assert slot.released
    with pytest.raises(EngineUnavailable):
        runtime.claim(ctx)


@pytest.mark.asyncio
async def test_slot_failed_native_cleanup_keeps_charge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: Any, **kwargs: Any) -> Any:
        raise EngineCleanupFailed("synthetic cleanup failure")

    monkeypatch.setattr(cache_module, "open_locked_snapshot", fail)
    runtime = FederatedRuntime(tmp_path, tmp_path)
    ctx = QueryContext(TENANT, 2, uuid4())
    slot = runtime.claim(ctx)
    mount = _prepared()
    engine = slot.start(mount)
    with pytest.raises(EngineUnavailable):
        await engine.query(ctx, "SELECT 1", max_rows=1, timeout_s=2)
    assert mount._password._secret is None
    slot.finish()
    assert slot.cache is not None and slot.cache.live_memory_mib == 512
    assert runtime.close(0) is False
    assert not slot.released


def test_preflight_slot_release_and_cross_tenant_rejection(tmp_path: Path) -> None:
    runtime = FederatedRuntime(tmp_path, tmp_path)
    slot = runtime.claim(QueryContext(uuid4(), 1, uuid4()))
    mount = _prepared()
    with pytest.raises(EngineUnavailable):
        slot.start(mount)
    assert mount._password._secret is None
    slot.finish()
    other = runtime.claim(QueryContext(TENANT, 1, uuid4()))
    assert other is not slot
    assert runtime.close(0)
    assert other.released


@pytest.mark.asyncio
async def test_source_guard_release_waits_for_native_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from datafoundation.connect.postgres_guard import SourceGuard

    closing = threading.Event()
    release = threading.Event()

    class SyntheticTransaction:
        rolled_back = False

        async def rollback(self) -> None:
            self.rolled_back = True

    class SyntheticGuardConnection:
        closed = False

        def is_closed(self) -> bool:
            return self.closed

        async def close(self, timeout: int = 1) -> None:
            self.closed = True

    class CloseBarrier:
        def __init__(self) -> None:
            self.native = duckdb.connect(
                ":memory:", config={"memory_limit": "512MiB", "threads": 2}
            )

        def cursor(self) -> Any:
            return self.native.cursor()

        def close(self) -> None:
            closing.set()
            assert release.wait(10)
            self.native.close()

    def open_native(*args: Any, postgres_mount: a.PreparedPostgres) -> Any:
        postgres_mount.discard()
        return CloseBarrier()

    monkeypatch.setattr(cache_module, "open_locked_snapshot", open_native)
    conn, tx = SyntheticGuardConnection(), SyntheticTransaction()
    guard = SourceGuard(conn, tx, 321)
    runtime = FederatedRuntime(tmp_path, tmp_path)
    ctx = QueryContext(TENANT, 1, uuid4())
    slot = runtime.claim(ctx)
    try:
        engine = slot.start(replace(_prepared(), guard=guard))
        assert (await engine.query(ctx, "SELECT 1", max_rows=1, timeout_s=2)).rows == ((1,),)
        slot.finish()
        assert await asyncio.to_thread(closing.wait, 3)
        assert not guard.closed and not tx.rolled_back and not conn.closed
        assert not await slot.finish_async(0.05)
        with pytest.raises(EngineBusy):
            runtime.claim(ctx)
        release.set()
        assert await slot.finish_async()
        assert guard.closed and tx.rolled_back and conn.closed
        assert slot.released
    finally:
        release.set()
        assert await asyncio.to_thread(runtime.close, 5)
