"""Real DuckDB tests of generation changes, budget and dedicated cursor timeout."""

from __future__ import annotations

import os
import signal
import threading
import time
import warnings
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import duckdb
import pytest

from datafoundation.engine import cache as cache_module
from datafoundation.engine.cache import CacheLimits, EngineBusy, InstanceCache
from datafoundation.engine.factory import (
    EngineUnavailable,
    SnapshotSpec,
    open_locked_snapshot,
)
from datafoundation.engine.query import (
    QueryResourceExceeded,
    QueryTimeout,
    read_bounded,
)

A = UUID(int=1)
B = UUID(int=2)
C = UUID(int=3)


@pytest.fixture
def spec(tmp_path: Path) -> SnapshotSpec:
    extension_dir = tmp_path / "extensions"
    extension_dir.mkdir()
    for tenant in (A, B, C):
        (tmp_path / "files" / str(tenant)).mkdir(parents=True)
    return SnapshotSpec(tmp_path, extension_dir, A)


@pytest.fixture
def cache() -> Iterator[InstanceCache]:
    instance = InstanceCache(
        CacheLimits(1024, busy_seconds=0.15, scan_seconds=0.02, idle_seconds=10)
    )
    yield instance
    assert instance.close()


def _eventually(expected: int, observe: Callable[[], int]) -> None:
    # The native instance now closes asynchronously; budget must stay charged
    # until close returns. Bounded wait, rather than assuming instant closure.
    deadline = time.monotonic() + 2
    while observe() != expected and time.monotonic() < deadline:
        time.sleep(0.005)
    assert observe() == expected


@pytest.mark.req("08:S-08")
def test_generation_drain_and_stale_rejection(cache: InstanceCache, spec: SnapshotSpec) -> None:
    cache.activate(spec, 1)
    with cache.acquire(A, 1) as old:
        old.cursor.execute("CREATE TABLE test_generation(x INT)")
        old.cursor.execute("INSERT INTO test_generation VALUES (1)")
        cache.activate(spec, 2)
        with pytest.raises(EngineUnavailable):
            cache.acquire(A, 1)
        with pytest.raises(EngineUnavailable):
            cache.activate(spec, 1)
        with pytest.raises(EngineUnavailable):
            cache.activate(replace(spec, preload=("httpfs",)), 2)
        with cache.acquire(A, 2) as new:
            assert cache.live_memory_mib == 1024
            assert old.cursor.execute("SELECT x FROM test_generation").fetchone() == (1,)
            assert new.cursor.execute(
                "SELECT count(*) FROM duckdb_tables() WHERE table_name='test_generation'"
            ).fetchone() == (0,)
    _eventually(512, lambda: cache.live_memory_mib)


@pytest.mark.req("08:S-08")
def test_singleflight_connection_shared_by_concurrent_leases(
    cache: InstanceCache, spec: SnapshotSpec
) -> None:
    cache.activate(spec, 1)
    barrier = threading.Barrier(4)

    def worker() -> int:
        with cache.acquire(A, 1) as lease:
            barrier.wait(timeout=5)
            return int(lease.cursor.execute("SELECT 42").fetchall()[0][0])

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(worker) for _ in range(4)]
        assert [future.result(timeout=10) for future in futures] == [42] * 4
    assert cache.live_instances == 1
    assert cache.live_memory_mib == 512
    # Parent and dedicated cursors share a database, but not their session state.
    with cache.acquire(A, 1) as lease:
        lease.cursor.execute("CREATE TABLE persisted_for_instance(x INT)")
        lease.cursor.execute("INSERT INTO persisted_for_instance VALUES (7)")
        lease.cursor.execute("SET VARIABLE probe=123")
    with cache.acquire(A, 1) as next_lease:
        assert next_lease.cursor.execute("SELECT x FROM persisted_for_instance").fetchone() == (7,)
        assert next_lease.cursor.execute("SELECT getvariable('probe')").fetchone() == (None,)


@pytest.mark.req("08:S-09")
def test_lru_and_overall_budget_include_draining_generation(
    spec: SnapshotSpec,
) -> None:
    cache = InstanceCache(CacheLimits(512, busy_seconds=0.1, scan_seconds=0.02))
    try:
        cache.activate(spec, 1)
        cache.activate(replace(spec, tenant_id=B), 1)
        with cache.acquire(A, 1):
            cache.activate(spec, 2)
            with pytest.raises(EngineBusy):
                cache.acquire(A, 2)
            with pytest.raises(EngineBusy):
                cache.acquire(B, 1)
            assert cache.live_instances == 1
            assert cache.live_memory_mib == 512
        _eventually(0, lambda: cache.live_instances)
        with cache.acquire(A, 2):
            assert cache.live_memory_mib == 512
        # The now-idle A instance must be evicted to admit B.
        with cache.acquire(B, 1):
            assert cache.live_instances == 1
            assert cache.live_memory_mib == 512
        with cache.acquire(A, 2):
            assert cache.live_instances == 1
    finally:
        assert cache.close()


@pytest.mark.req("08:S-07")
def test_tenant_concurrency_does_not_block_other_tenant(
    cache: InstanceCache, spec: SnapshotSpec
) -> None:
    cache.activate(spec, 1)
    cache.activate(replace(spec, tenant_id=B), 1)
    leases = [cache.acquire(A, 1) for _ in range(4)]
    try:
        with cache.acquire(B, 1) as b:
            assert b.cursor.execute("SELECT 12").fetchone() == (12,)
        with pytest.raises(EngineBusy):
            cache.acquire(A, 1)
        # Concurrency cap spans draining and new generations.
        cache.activate(spec, 2)
        with pytest.raises(EngineBusy):
            cache.acquire(A, 2)
    finally:
        for lease in leases:
            lease.release()
    _eventually(512, lambda: cache.live_memory_mib)


@pytest.mark.req("08:S-08")
def test_idle_reaper(spec: SnapshotSpec) -> None:
    cache = InstanceCache(CacheLimits(512, idle_seconds=0.06, scan_seconds=0.01))
    try:
        cache.activate(spec, 1)
        with cache.acquire(A, 1):
            time.sleep(0.09)
            assert cache.live_instances == 1
        deadline = time.monotonic() + 2
        while cache.live_instances and time.monotonic() < deadline:
            time.sleep(0.01)
        assert cache.live_instances == 0
        assert cache.live_memory_mib == 0
    finally:
        assert cache.close()


@pytest.mark.req("08:S-08")
def test_failed_creation_releases_reservation_and_can_retry(
    cache: InstanceCache, spec: SnapshotSpec
) -> None:
    broken = replace(spec, extension_dir=spec.data_dir / "missing")
    cache.activate(broken, 1)
    with pytest.raises(EngineUnavailable):
        cache.acquire(A, 1)
    assert cache.live_memory_mib == 0
    cache.activate(spec, 2)
    with cache.acquire(A, 2):
        assert cache.live_memory_mib == 512


@pytest.mark.req("08:S-06")
def test_query_timeout_isolated_and_next_query_works(
    cache: InstanceCache, spec: SnapshotSpec
) -> None:
    cache.activate(spec, 1)
    start = time.monotonic()
    with pytest.raises(QueryTimeout):
        read_bounded(
            cache,
            A,
            1,
            "SELECT sum(hash(i)) FROM range(100000000000) r(i)",
            max_rows=1,
            timeout_s=0.12,
            grace_s=1.0,
        )
    assert time.monotonic() - start < 2
    result = read_bounded(cache, A, 1, "SELECT 42 AS answer", max_rows=1, timeout_s=2)
    assert result.rows == ((42,),)
    assert result.columns == ("answer",)
    assert not result.truncated
    assert cache.live_instances == 1


@pytest.mark.req("08:S-06")
def test_drain_interrupts_old_cursor_without_touching_new_generation(
    spec: SnapshotSpec,
) -> None:
    cache = InstanceCache(CacheLimits(1024, drain_seconds=0.1, scan_seconds=0.01))
    try:
        cache.activate(spec, 1)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                read_bounded,
                cache,
                A,
                1,
                "SELECT sum(hash(i)) FROM range(100000000000) r(i)",
                max_rows=1,
                timeout_s=4,
            )
            deadline = time.monotonic() + 2
            while not cache.live_leases and time.monotonic() < deadline:
                time.sleep(0.01)
            assert cache.live_leases == 1
            cache.activate(spec, 2)
            result = read_bounded(cache, A, 2, "SELECT 11", max_rows=1, timeout_s=2)
            assert result.rows == ((11,),)
            with pytest.raises(QueryTimeout):
                future.result(timeout=2)
        _eventually(1, lambda: cache.live_instances)
    finally:
        assert cache.close()


@pytest.mark.req("08:S-06")
def test_streaming_result_is_bounded_with_exact_truncation(
    cache: InstanceCache, spec: SnapshotSpec
) -> None:
    cache.activate(spec, 1)
    large = read_bounded(
        cache, A, 1, "SELECT i FROM range(?) r(i)", [6000], max_rows=1025, timeout_s=2
    )
    assert len(large.rows) == 1025 and large.rows[-1] == (1024,) and large.truncated
    exact = read_bounded(
        cache, A, 1, "SELECT i FROM range(?) r(i)", [1025], max_rows=1025, timeout_s=2
    )
    assert len(exact.rows) == 1025 and not exact.truncated


@pytest.mark.req("08:S-08")
def test_close_waits_for_lease_and_closes_admissions(spec: SnapshotSpec) -> None:
    cache = InstanceCache(CacheLimits(512))
    cache.activate(spec, 1)
    lease = cache.acquire(A, 1)
    try:
        assert not cache.close(timeout_s=0.02)
        assert cache.live_memory_mib == 512
        with pytest.raises(EngineUnavailable):
            cache.acquire(A, 1)
        with pytest.raises(EngineUnavailable):
            cache.activate(spec, 2)
    finally:
        lease.release()
    assert cache.close()
    assert cache.live_memory_mib == 0


@pytest.mark.req("08:S-09")
def test_invalid_cache_bounds_and_impossible_budget(spec: SnapshotSpec) -> None:
    with pytest.raises(ValueError):
        CacheLimits(512, max_instances=0)
    with pytest.raises(ValueError):
        CacheLimits(512, tenant_concurrency=0)
    with pytest.raises(ValueError):
        CacheLimits(512, idle_seconds=0)
    cache = InstanceCache(CacheLimits(256, busy_seconds=0.02))
    try:
        with pytest.raises(ValueError):
            cache.activate(spec, -1)
        with pytest.raises(EngineUnavailable):
            cache.acquire(A, 0)
        cache.activate(spec, 1)
        cache.activate(spec, 1)
        with pytest.raises(EngineBusy):
            cache.acquire(A, 1)
        assert cache.live_memory_mib == 0
    finally:
        assert cache.close()


@pytest.mark.req("08:S-08")
def test_bad_instance_retired_and_double_release_is_safe(
    cache: InstanceCache, spec: SnapshotSpec
) -> None:
    cache.activate(spec, 1)
    bad = cache.acquire(A, 1)
    bad.mark_bad()
    try:
        with cache.acquire(A, 1) as healthy:
            assert healthy.cursor.execute("SELECT 5").fetchone() == (5,)
            assert cache.live_memory_mib == 1024
    finally:
        bad.release()
        bad.release()
        bad.interrupt()
    _eventually(512, lambda: cache.live_memory_mib)


@pytest.mark.req("08:S-06")
def test_query_errors_do_not_leak_native_information_or_cursor(
    cache: InstanceCache, spec: SnapshotSpec
) -> None:
    cache.activate(spec, 1)
    with pytest.raises(ValueError):
        read_bounded(cache, A, 1, "SELECT 1", max_rows=0, timeout_s=1)
    with pytest.raises(EngineUnavailable, match="^query execution failed$"):
        read_bounded(cache, A, 1, "SELECT * FROM absent_private_table", max_rows=1, timeout_s=1)
    assert cache.live_leases == 0
    assert read_bounded(cache, A, 1, "SELECT 2", max_rows=1, timeout_s=1).rows == ((2,),)


@pytest.mark.req("08:S-05")
def test_native_memory_limit_and_query_recovery(cache: InstanceCache, spec: SnapshotSpec) -> None:
    cache.activate(spec, 1)
    with pytest.raises(QueryResourceExceeded):
        read_bounded(
            cache,
            A,
            1,
            "SELECT count(*) FROM (SELECT i, count(*) FROM range(60000000) t(i) GROUP BY i)",
            max_rows=1,
            timeout_s=10,
        )
    assert cache.live_leases == 0
    assert read_bounded(cache, A, 1, "SELECT 42", max_rows=1, timeout_s=1).rows == ((42,),)


class _BlockedNative:
    """Test-only wrapper around a real native instance, stalling one operation."""

    def __init__(
        self, native: duckdb.DuckDBPyConnection, *, close: bool = False, cursor: bool = False
    ) -> None:
        self.native = native
        self.block_close = close
        self.block_cursor = cursor
        self.entered = threading.Event()
        self.resume = threading.Event()

    def _stall(self) -> None:
        self.entered.set()
        if not self.resume.wait(10):
            raise RuntimeError("test fixture stall timeout")

    def cursor(self) -> duckdb.DuckDBPyConnection:
        if self.block_cursor:
            self._stall()
        return self.native.cursor()

    def close(self) -> None:
        if self.block_close:
            self._stall()
        self.native.close()


@pytest.mark.req("08:S-09")
def test_stalled_native_close_retains_budget_and_control_plane_remains_responsive(
    spec: SnapshotSpec,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocked = _BlockedNative(open_locked_snapshot(spec), close=True)

    def build(value: SnapshotSpec) -> _BlockedNative | duckdb.DuckDBPyConnection:
        return blocked if value.tenant_id == A else open_locked_snapshot(value)

    monkeypatch.setattr(cache_module, "open_locked_snapshot", build)
    cache = InstanceCache(CacheLimits(1024, busy_seconds=0.2, scan_seconds=0.01))
    try:
        for tenant in (A, B, C):
            cache.activate(replace(spec, tenant_id=tenant), 1)
        with cache.acquire(A, 1):
            pass
        cache.activate(spec, 2)
        assert blocked.entered.wait(2)
        # Native close is stalled but a different tenant runs a real query.
        with cache.acquire(B, 1) as other:
            assert other.cursor.execute("SELECT 17").fetchone() == (17,)
            assert cache.live_memory_mib == 1024
            with pytest.raises(EngineBusy):
                cache.acquire(C, 1)
        started = time.monotonic()
        assert not cache.close(timeout_s=0.05)
        assert time.monotonic() - started < 1
        _eventually(512, lambda: cache.live_memory_mib)
    finally:
        blocked.resume.set()
        assert cache.close(timeout_s=3)
        assert cache.live_memory_mib == 0


@pytest.mark.req("08:S-09")
def test_stalled_native_cursor_keeps_reservation_and_never_returns_stale_lease(
    spec: SnapshotSpec,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocked = _BlockedNative(open_locked_snapshot(spec), cursor=True)

    def build(value: SnapshotSpec) -> _BlockedNative | duckdb.DuckDBPyConnection:
        return blocked if value.tenant_id == A else open_locked_snapshot(value)

    monkeypatch.setattr(cache_module, "open_locked_snapshot", build)
    cache = InstanceCache(CacheLimits(1024, busy_seconds=0.2, scan_seconds=0.01))
    try:
        for tenant in (A, B, C):
            cache.activate(replace(spec, tenant_id=tenant), 1)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(cache.acquire, A, 1)
            assert blocked.entered.wait(2)
            cache.activate(spec, 2)
            with pytest.raises(EngineUnavailable):
                future.result(timeout=1)
            assert cache.pending_cursors == 1
            with cache.acquire(B, 1) as other:
                assert other.cursor.execute("SELECT 19").fetchone() == (19,)
                assert cache.live_memory_mib == 1024
                with pytest.raises(EngineBusy):
                    cache.acquire(C, 1)
            started = time.monotonic()
            assert not cache.close(timeout_s=0.05)
            assert time.monotonic() - started < 1
            _eventually(512, lambda: cache.live_memory_mib)
    finally:
        blocked.resume.set()
        assert cache.close(timeout_s=3)
        assert cache.pending_cursors == 0
        assert cache.live_memory_mib == 0


@pytest.mark.req("08:S-09")
def test_cursor_deadline_without_generation_change(
    spec: SnapshotSpec,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocked = _BlockedNative(open_locked_snapshot(spec), cursor=True)
    monkeypatch.setattr(cache_module, "open_locked_snapshot", lambda value: blocked)
    cache = InstanceCache(CacheLimits(512, busy_seconds=0.1, scan_seconds=0.01))
    try:
        cache.activate(spec, 1)
        started = time.monotonic()
        with pytest.raises(EngineUnavailable, match="cursor creation timed out"):
            cache.acquire(A, 1)
        assert blocked.entered.is_set()
        assert time.monotonic() - started < 1
        assert cache.pending_cursors == 1 and cache.live_memory_mib == 512
    finally:
        blocked.resume.set()
        assert cache.close(timeout_s=3)


@pytest.mark.req("08:S-08")
def test_forked_child_rejects_inherited_cache_and_lease(
    cache: InstanceCache,
    spec: SnapshotSpec,
) -> None:
    cache.activate(spec, 1)
    with cache.acquire(A, 1) as lease:
        # Intentionally fork a threaded Linux process, exercising ONLY the
        # fail-closed PID guards. Child must not call DuckDB or exit via atexit.
        # Python 3.12 warns on this exact test scenario.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            pid = os.fork()
        if pid == 0:
            try:
                for call in (
                    lambda: cache.live_instances,
                    lambda: cache.acquire(A, 1),
                    cache.close,
                    lambda: lease.cursor,
                    lease.release,
                    lease.interrupt,
                ):
                    try:
                        call()
                    except EngineUnavailable:
                        continue
                    os._exit(2)
                os._exit(0)
            except BaseException:
                os._exit(3)
        deadline = time.monotonic() + 2
        while True:
            waited, status = os.waitpid(pid, os.WNOHANG)
            if waited:
                assert os.waitstatus_to_exitcode(status) == 0
                break
            if time.monotonic() >= deadline:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                pytest.fail("forked child touched inherited synchronization")
            time.sleep(0.01)
        assert lease.cursor.execute("SELECT 23").fetchone() == (23,)


@pytest.mark.req("08:S-09")
def test_native_cursor_creation_failure_releases_reservation(
    spec: SnapshotSpec,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native = open_locked_snapshot(spec)

    class FailsCursor:
        def cursor(self) -> duckdb.DuckDBPyConnection:
            raise RuntimeError("native cursor creation failed")

        def close(self) -> None:
            native.close()

    monkeypatch.setattr(cache_module, "open_locked_snapshot", lambda value: FailsCursor())
    cache = InstanceCache(CacheLimits(512, busy_seconds=0.2))
    try:
        cache.activate(spec, 1)
        with pytest.raises(EngineUnavailable):
            cache.acquire(A, 1)
        _eventually(0, lambda: cache.live_memory_mib)
        assert cache.pending_cursors == 0
        with pytest.raises(ValueError):
            cache.close(timeout_s=-1)
    finally:
        assert cache.close()


@pytest.mark.req("08:S-09")
def test_native_parent_close_failure_quarantines_budget(
    spec: SnapshotSpec,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native = open_locked_snapshot(spec)

    class FailsClose:
        def cursor(self) -> duckdb.DuckDBPyConnection:
            return native.cursor()

        def close(self) -> None:
            # Simulate uncertain native failure after real cleanup, so the test
            # itself does not leave a native connection behind.
            native.close()
            raise RuntimeError("native close status unknown")

    monkeypatch.setattr(cache_module, "open_locked_snapshot", lambda value: FailsClose())
    cache = InstanceCache(CacheLimits(512, busy_seconds=0.1))
    cache.activate(spec, 1)
    with cache.acquire(A, 1) as lease:
        assert lease.cursor.execute("SELECT 1").fetchone() == (1,)
    with pytest.raises(EngineUnavailable, match="lease released"):
        _ = lease.cursor
    cache.activate(spec, 2)
    with pytest.raises(EngineBusy):
        cache.acquire(A, 2)
    assert not cache.close(timeout_s=0.05)
    assert cache.live_memory_mib == 512


@pytest.mark.req("08:S-09")
def test_native_cursor_close_failure_quarantines_parent(
    spec: SnapshotSpec,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native = open_locked_snapshot(spec)
    cursor = native.cursor()

    class FailsCursorClose:
        def close(self) -> None:
            cursor.close()
            raise RuntimeError("native cursor close status unknown")

    class Parent:
        def cursor(self) -> FailsCursorClose:
            return FailsCursorClose()

        def close(self) -> None:
            pytest.fail("quarantined parent must not be assumed safe to close")

    monkeypatch.setattr(cache_module, "open_locked_snapshot", lambda value: Parent())
    cache = InstanceCache(CacheLimits(512, busy_seconds=0.1))
    try:
        cache.activate(spec, 1)
        lease = cache.acquire(A, 1)
        lease.release()
        assert cache.live_leases == 0
        assert cache.live_memory_mib == 512
        with pytest.raises(EngineBusy):
            cache.acquire(A, 1)
        assert not cache.close(timeout_s=0.05)
    finally:
        # Explicit fixture cleanup; not an engine budget refund.
        native.close()


@pytest.mark.req("08:S-09")
def test_stalled_creation_does_not_refund_budget(
    spec: SnapshotSpec,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = threading.Event()
    resume = threading.Event()
    native = open_locked_snapshot(spec)

    def build(value: SnapshotSpec) -> duckdb.DuckDBPyConnection:
        entered.set()
        if not resume.wait(10):
            raise RuntimeError("fixture stalled")
        return native

    monkeypatch.setattr(cache_module, "open_locked_snapshot", build)
    cache = InstanceCache(CacheLimits(512, busy_seconds=0.1, create_seconds=0.1))
    try:
        cache.activate(spec, 1)
        with pytest.raises(EngineUnavailable):
            cache.acquire(A, 1)
        assert entered.is_set()
        assert cache.live_memory_mib == 512 and cache.live_instances == 1
        assert not cache.close(timeout_s=0.05)
    finally:
        resume.set()
        assert cache.close(timeout_s=3)
        assert cache.live_memory_mib == 0


@pytest.mark.req("08:S-06")
def test_stalled_native_interrupt_does_not_block_control_thread(
    spec: SnapshotSpec,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native = open_locked_snapshot(spec)
    cursor = native.cursor()
    entered = threading.Event()
    resume = threading.Event()

    class StalledInterrupt:
        def interrupt(self) -> None:
            entered.set()
            if not resume.wait(10):
                raise RuntimeError("fixture stalled")

        def close(self) -> None:
            cursor.close()

    class Parent:
        def cursor(self) -> StalledInterrupt:
            return StalledInterrupt()

        def close(self) -> None:
            native.close()

    monkeypatch.setattr(cache_module, "open_locked_snapshot", lambda value: Parent())
    cache = InstanceCache(CacheLimits(512))
    cache.activate(spec, 1)
    lease = cache.acquire(A, 1)
    try:
        lease.interrupt()
        assert entered.wait(1)
        started = time.monotonic()
        lease.interrupt()  # already in-flight, no second native interrupt thread
        assert not cache.close(timeout_s=0.05)
        assert time.monotonic() - started < 1
        assert cache.live_memory_mib == 512
    finally:
        resume.set()
        lease.release()
        assert cache.close(timeout_s=3)


@pytest.mark.req("08:S-07")
def test_expired_admission_cannot_succeed_after_late_capacity_release(spec: SnapshotSpec) -> None:
    cache = InstanceCache(CacheLimits(512, tenant_concurrency=1, busy_seconds=0.12))
    cache.activate(spec, 1)
    first = cache.acquire(A, 1)
    started = threading.Event()

    def contender() -> None:
        started.set()
        with cache.acquire(A, 1):
            pytest.fail("expired admission incorrectly obtained capacity")

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            waiting = executor.submit(contender)
            assert started.wait(1)
            # Hold the condition beyond the waiting caller's queue deadline.
            # This deliberately simulates late scheduling, not native I/O.
            time.sleep(0.03)
            with cache._condition:
                time.sleep(0.16)
                first.release()
            with pytest.raises(EngineBusy):
                waiting.result(timeout=2)
    finally:
        first.release()
        assert cache.close()
