"""Deterministic initialization waiter vs idle reaper/LRU/generation race."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest

from datafoundation.engine.cache import CacheLimits, EngineBusy, InstanceCache
from datafoundation.engine.factory import EngineUnavailable, SnapshotSpec

A, B = UUID(int=1), UUID(int=2)


def _spec(root: Path) -> SnapshotSpec:
    ext = root / "extensions"
    ext.mkdir()
    for tenant in (A, B):
        (root / "files" / str(tenant)).mkdir(parents=True)
    return SnapshotSpec(root, ext, A)


def _pause_after_build(
    cache: InstanceCache, monkeypatch: pytest.MonkeyPatch
) -> tuple[threading.Event, threading.Event]:
    paused, resume = threading.Event(), threading.Event()
    original = cache._condition.wait

    def wait(timeout: float | None = None) -> bool:
        result = original(timeout)
        # Delay only the specific acquiring thread after native build completes;
        # do not pause any maintenance, cursor, close or other caller thread.
        if threading.current_thread().name.startswith("df-test-waiter") and not paused.is_set():
            if any(not e.creating and e.connection is not None for e in cache._entries):
                cache._condition.release()
                try:
                    paused.set()
                    assert resume.wait(3)
                finally:
                    cache._condition.acquire()
        return result

    monkeypatch.setattr(cache._condition, "wait", wait)
    return paused, resume


@pytest.mark.security
@pytest.mark.req("08:S-08")
def test_ready_initialization_waiter_survives_idle_and_lru(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = _spec(tmp_path)
    cache = InstanceCache(CacheLimits(512, idle_seconds=0.06, scan_seconds=0.01, busy_seconds=0.12))
    paused, resume = _pause_after_build(cache, monkeypatch)
    try:
        cache.activate(spec, 1)
        cache.activate(replace(spec, tenant_id=B), 1)

        def acquire() -> int:
            with cache.acquire(A, 1) as lease:
                return int(lease.cursor.execute("SELECT 42").fetchall()[0][0])

        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="df-test-waiter") as pool:
            future = pool.submit(acquire)
            try:
                assert paused.wait(3)
                # Drive the real reaper beyond the exact original idle limit.
                with cache._condition:
                    entry = next(e for e in cache._entries if e.spec.tenant_id == A)
                    cache._reap_locked(entry.last_used + cache.limits.idle_seconds + 0.001)
                    assert entry.retired_at is None
                with pytest.raises(EngineBusy):
                    cache.acquire(B, 1)
                assert cache.live_memory_mib == 512
            finally:
                resume.set()
            assert future.result(timeout=3) == 42
        # Once the waiter/lease actually ends, normal idle or LRU may free it.
        with cache.acquire(B, 1):
            assert cache.live_memory_mib == 512
    finally:
        resume.set()
        assert cache.close()


@pytest.mark.security
@pytest.mark.req("08:S-08")
def test_ready_waiter_cannot_block_explicit_generation_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = _spec(tmp_path)
    cache = InstanceCache(CacheLimits(512, idle_seconds=0.06, scan_seconds=0.01, busy_seconds=0.12))
    paused, resume = _pause_after_build(cache, monkeypatch)
    try:
        cache.activate(spec, 1)
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="df-test-waiter") as pool:
            future = pool.submit(cache.acquire, A, 1)
            try:
                assert paused.wait(3)
                cache.activate(spec, 2)
                deadline = time.monotonic() + 2
                while cache.live_memory_mib and time.monotonic() < deadline:
                    time.sleep(0.005)
                assert cache.live_memory_mib == 0
            finally:
                resume.set()
            with pytest.raises(EngineUnavailable):
                future.result(timeout=3)
        with cache.acquire(A, 2):
            assert cache.live_memory_mib == 512
    finally:
        resume.set()
        assert cache.close()
