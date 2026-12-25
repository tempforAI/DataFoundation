"""Reserved genuine source reader: a full bounded result, never a partial sync.

Uses the real current owner/job admission, trusted worker PG locator, locked
native connection and same actual effective timeout. Only initial complete
results are implemented. No lake write, registration, progress or durable job
completion; the orchestrator must recheck again before any actual native write.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import duckdb

from datafoundation.config import Settings
from datafoundation.engine.factory import EngineCleanupFailed
from datafoundation.engine.lake_sync_append import _cell, _checked_rows
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.engine.worker import await_owned_thread
from datafoundation.engine.worker_postgres import (
    WorkerPostgresLocator,
    WorkerPostgresRead,
    open_reserved_worker_postgres,
)
from datafoundation.jobs.errors import LeaseLost
from datafoundation.jobs.registry import JobContext
from datafoundation.pipeline.sync_admission import (
    SyncAdmission,
    SyncAdmissionInvalid,
    verify_initial_sync_read,
)

_MAX_ROWS = 10_000
_MAX_CELLS = 100_000
_MAX_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class CompleteSyncInput:
    admission: SyncAdmission = field(repr=False)
    rows: tuple[tuple[object, ...], ...] = field(repr=False)
    retained_bytes: int


def _native_read(
    read: WorkerPostgresRead, admitted: SyncAdmission, canceled: threading.Event
) -> CompleteSyncInput:
    con = read.connection
    if (
        type(read) is not WorkerPostgresRead
        or type(admitted) is not SyncAdmission
        or not 0 < read.effective_timeout_s <= 30
        or not 1 <= admitted.plan.max_rows <= _MAX_ROWS
        or admitted.plan.visible_relations
        or any(admitted.plan.output_masks)
    ):
        raise SyncAdmissionInvalid()
    deadline = time.monotonic() + read.effective_timeout_s
    stop = threading.Event()
    cursor = con.cursor()
    retained: list[tuple[object, ...]] = []
    owned_bytes = 0
    cells = 0

    def check() -> None:
        if canceled.is_set():
            raise LeaseLost(str(admitted.job_id))
        if time.monotonic() >= deadline:
            raise SyncAdmissionInvalid("sync_source_timeout")

    def interrupt() -> None:
        while not stop.wait(0.01):
            if canceled.is_set() or time.monotonic() >= deadline:
                try:
                    cursor.interrupt()
                except duckdb.Error:
                    return  # The owner still joins and proves cursor/native close.

    watcher = threading.Thread(target=interrupt, name="df-sync-source-interrupt", daemon=True)
    started = False
    try:
        watcher.start()
        started = True
        check()
        cursor.execute(admitted.plan.sql, dict(admitted.plan.parameters))
        if tuple(item[0] for item in cursor.description) != admitted.names:
            raise SyncAdmissionInvalid("sync_source_changed")
        while True:
            check()
            row = cursor.fetchone()
            if row is None:
                break  # Actual EOF of the fixed cap+sentinel rewrite.
            if len(retained) >= admitted.plan.max_rows or len(row) != len(
                admitted.definition.columns
            ):
                raise SyncAdmissionInvalid("sync_source_too_large")
            cells += len(row)
            if cells > _MAX_CELLS:
                raise SyncAdmissionInvalid("sync_source_too_large")
            # Bound native scalar conversion/owned Python values; preserve
            # actual raw typed Decimal/date/integer rather than web JSON strings.
            wire_bound = sum(
                _cell(v, c.engine_type)
                for v, c in zip(row, admitted.definition.columns, strict=True)
            )
            owned_bytes += max(
                wire_bound, sys.getsizeof(row) + sum(sys.getsizeof(v) for v in row) + 64
            )
            if owned_bytes > _MAX_BYTES:
                raise SyncAdmissionInvalid("sync_source_too_large")
            retained.append(row)
        check()
        result = tuple(retained)
        if admitted.definition.initial_window is not None:
            # NULL/duplicate or non-ordered cursor cannot advance a real run.
            _checked_rows(
                admitted.definition,
                admitted.definition.initial_window,
                result,
                next_value=None,
                eof=True,
            )
        return CompleteSyncInput(admitted, result, owned_bytes)
    except (LeaseLost, SyncAdmissionInvalid):
        raise
    except (duckdb.Error, ValueError, TypeError, OverflowError):
        raise SyncAdmissionInvalid("sync_source_unavailable") from None
    finally:
        stop.set()
        if started:
            watcher.join()
        try:
            cursor.close()
        except Exception:
            raise EngineCleanupFailed("worker source cursor close unconfirmed") from None


async def read_initial_sync_source(
    ctx: JobContext, settings: Settings, worker: WorkerSnapshotSettings, admitted: SyncAdmission
) -> CompleteSyncInput:
    if type(worker) is not WorkerSnapshotSettings or worker.data_dir != Path(settings.data_dir):
        raise SyncAdmissionInvalid()
    await verify_initial_sync_read(ctx, settings, admitted)
    binding = admitted.binding
    locator = WorkerPostgresLocator(
        binding.tenant, binding.source, binding.dataset, binding.version, binding.native_identity
    )
    spec = worker.task(ctx.job.tenant_id, ctx.job.id, preload=("postgres",))
    canceled = threading.Event()

    async def lease_monitor() -> None:
        await ctx.lease_lost.wait()
        canceled.set()

    async with open_reserved_worker_postgres(
        ctx.db, settings, spec, locator, timeout_s=min(30, admitted.definition.timeout_seconds)
    ) as read:
        await verify_initial_sync_read(ctx, settings, admitted)
        monitor = asyncio.create_task(lease_monitor())
        native = asyncio.create_task(await_owned_thread(_native_read, read, admitted, canceled))
        try:
            result = await asyncio.shield(native)
        except asyncio.CancelledError:
            canceled.set()
            while not native.done():
                try:
                    await asyncio.shield(native)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not native.cancelled():
                native.exception()  # observe actual late completion, never publish it
            raise
        finally:
            monitor.cancel()
            # Native work was already physically observed above; monitoring
            # cancellation cannot be interpreted as a source/worker refund.
            await asyncio.gather(monitor, return_exceptions=True)
        await verify_initial_sync_read(ctx, settings, admitted)
    # Context success proves native instance/guard cleanup, not job success.
    await verify_initial_sync_read(ctx, settings, admitted)
    return result
