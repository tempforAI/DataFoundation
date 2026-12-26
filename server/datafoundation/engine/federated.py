"""A single pre-reserved, short-lived server PostgreSQL native instance."""

from __future__ import annotations

import asyncio
import os
import threading
from concurrent.futures import Future
from pathlib import Path

from datafoundation.connect.postgres_attach import PreparedPostgres
from datafoundation.connect.postgres_guard import SourceGuard

from .async_query import AsyncSnapshotEngine, QueryContext
from .cache import CacheLimits, EngineBusy, InstanceCache
from .factory import EngineUnavailable, SnapshotSpec


class FederatedSlot:
    """One trusted query owns this slot from preflight through native close."""

    def __init__(self, ctx: QueryContext, data_dir: Path, extension_dir: Path) -> None:
        self.ctx = ctx
        self._pid = os.getpid()
        self._data_dir, self._extension_dir = data_dir, extension_dir
        self.cache: InstanceCache | None = None
        self.engine: AsyncSnapshotEngine | None = None
        self.finished = False
        self._guard: SourceGuard | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._cleanup: Future[None] | None = None
        self._lock = threading.RLock()

    def _check_process(self) -> None:
        if self._pid != os.getpid():
            raise EngineUnavailable("federated slot belongs to another process")

    def adopt_guard(self, guard: SourceGuard) -> None:
        self._check_process()
        with self._lock:
            if self.finished or (self._guard is not None and self._guard is not guard):
                raise EngineUnavailable("federated guard unavailable")
            self._loop = asyncio.get_running_loop()
            self._guard = guard

    def start(self, mount: PreparedPostgres) -> AsyncSnapshotEngine:
        self._check_process()
        with self._lock:
            if (
                self.finished
                or self.cache is not None
                or mount.binding.tenant != self.ctx.tenant_id
            ):
                mount.discard()
                raise EngineUnavailable("federated slot unavailable")
            try:
                if mount.guard is not None:
                    self.adopt_guard(mount.guard)
                self.cache = cache = InstanceCache(CacheLimits(512, 1, 1), postgres_mount=mount)
                cache.activate(
                    SnapshotSpec(
                        self._data_dir,
                        self._extension_dir,
                        self.ctx.tenant_id,
                        preload=("postgres",),
                    ),
                    self.ctx.generation,
                )
                self.engine = AsyncSnapshotEngine(cache, controller_threads=1, max_pending=1)
                return self.engine
            except BaseException:
                mount.discard()
                self.finish()
                raise

    def finish(self) -> None:
        self._check_process()
        with self._lock:
            if not self.finished:
                self.finished = True
                if self.engine is not None:
                    self.engine.close()
                if self.cache is not None:
                    # Never block the async caller on native cleanup. A still-live
                    # reservation stays owned by this slot until actual close.
                    self.cache.close(timeout_s=0)
                if self._guard is not None and self._loop is not None:
                    cleanup = self._release_guard()
                    try:
                        self._cleanup = asyncio.run_coroutine_threadsafe(cleanup, self._loop)
                    except RuntimeError:
                        # Loop shutdown cannot be represented as native/PG close.
                        cleanup.close()

    async def _release_guard(self) -> None:
        guard = self._guard
        if guard is None:
            return
        # Do not return the slot or release the source lock merely because an
        # HTTP request was canceled; an actual native close owns this boundary.
        while self.cache is not None and self.cache.live_instances:
            await asyncio.sleep(0.05)
        await guard.close()

    async def finish_async(self, timeout_s: float = 5) -> bool:
        self.finish()
        try:
            async with asyncio.timeout(timeout_s):
                while not self.released:
                    await asyncio.sleep(0.01)
                if self._cleanup is not None:
                    await asyncio.shield(asyncio.wrap_future(self._cleanup))
                return True
        except Exception:
            return False

    def wait_closed(self, timeout_s: float) -> bool:
        self._check_process()
        if self.cache is not None and not self.cache.close(timeout_s=timeout_s):
            return False
        if self._cleanup is not None:
            try:
                self._cleanup.result(timeout=timeout_s)
            except Exception:
                return False
        return self.released

    def owns_guard(self, guard: SourceGuard | None) -> bool:
        self._check_process()
        with self._lock:
            return guard is not None and self._guard is guard

    @property
    def released(self) -> bool:
        self._check_process()
        with self._lock:
            return (
                self.finished
                and (self.cache is None or self.cache.live_instances == 0)
                and (self._guard is None or self._guard.closed)
            )


class FederatedRuntime:
    """Fixed capacity, no queue or extra native allocation on contention."""

    def __init__(self, data_dir: Path, extension_dir: Path) -> None:
        self._data_dir, self._extension_dir = data_dir, extension_dir
        self._pid = os.getpid()
        self._lock = threading.Lock()
        self._slot: FederatedSlot | None = None
        self._closed = False

    def _check_process(self) -> None:
        if self._pid != os.getpid():
            raise EngineUnavailable("federated slot belongs to another process")

    def claim(self, ctx: QueryContext) -> FederatedSlot:
        self._check_process()
        with self._lock:
            if self._closed:
                raise EngineUnavailable("federated runtime closed")
            if self._slot is not None and not self._slot.released:
                raise EngineBusy("federated capacity unavailable")
            self._slot = FederatedSlot(ctx, self._data_dir, self._extension_dir)
            return self._slot

    def close(self, timeout_s: float = 5) -> bool:
        self._check_process()
        with self._lock:
            self._closed = True
            slot = self._slot
            if slot is not None:
                slot.finish()
        return slot is None or slot.wait_closed(timeout_s)
