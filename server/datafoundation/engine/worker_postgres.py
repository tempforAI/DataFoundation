"""Reserved, short-lived worker read context; never registered or user callable.

The trusted caller owns admission, fixed read plan, row limits and EOF. Its
native operations must use await_owned_thread: a context cannot cancel a
thread it does not own. No server cache, lake attachment or caller SQL API.
"""

from __future__ import annotations

import asyncio
import math
import os
import threading
from collections.abc import AsyncIterator, Coroutine
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import duckdb

from datafoundation.config import Role, Settings
from datafoundation.connect.native_identity import BoundIdentity
from datafoundation.connect.postgres_attach import PreparedPostgres, _binding
from datafoundation.connect.postgres_guard import (
    prepare_guarded,
    source_fallback_ms,
    verify_guarded_current,
)
from datafoundation.store import Database

from .factory import EngineCleanupFailed, EngineUnavailable, SnapshotSpec
from .resources import measured_memory_limit_bytes
from .runtime import WorkerSnapshotSettings
from .worker import worker_snapshot

_PID = os.getpid()
_SLOT = threading.Lock()
# An unknown native or guard close cannot be converted to capacity available.
_QUARANTINE: list[tuple[PreparedPostgres | None, object | None, object | None]] = []


@dataclass(frozen=True)
class WorkerPostgresLocator:
    tenant_id: UUID
    source_id: UUID
    dataset_id: UUID
    config_version: int
    native_identity: BoundIdentity


@dataclass(frozen=True, repr=False)
class WorkerPostgresRead:
    connection: duckdb.DuckDBPyConnection
    effective_timeout_s: float


def _validate(
    settings: Settings, spec: SnapshotSpec, locator: WorkerPostgresLocator, timeout_s: float
) -> None:
    if (
        type(spec) is not SnapshotSpec
        or type(locator) is not WorkerPostgresLocator
        or settings.role is not Role.WORKER
        or settings.tier != 2
        or settings.deploy_mode != "single"
        or spec.role != "worker"
        or spec.data_dir != Path(settings.data_dir)
        or spec.preload != ("postgres",)
        or spec.tenant_id != locator.tenant_id
        or not all(
            isinstance(v, UUID)
            for v in (locator.tenant_id, locator.source_id, locator.dataset_id, spec.job_id)
        )
        or type(locator.config_version) is not int
        or locator.config_version < 1
        or type(locator.native_identity) is not BoundIdentity
        or locator.native_identity.config_version != locator.config_version
        or type(timeout_s) not in (int, float)
        or not math.isfinite(timeout_s)
        or not 0 < timeout_s <= 300
    ):
        raise EngineUnavailable("worker postgres admission unavailable")
    limit = measured_memory_limit_bytes()
    if limit is None:
        raise EngineUnavailable("worker postgres memory limit unavailable")
    worker = WorkerSnapshotSettings.from_settings(
        settings, spec.extension_dir, container_limit_mib=limit // (1024 * 1024)
    )
    # Both the configured scheduler concurrency and an upper bound on each
    # task's native memory plus reader plan overhead must fit the engine budget.
    # Does not authorize registration of additional unaccounted heavy kinds.
    concurrency = int(settings.worker_concurrency)
    if (
        not 1 <= concurrency <= 16
        or spec.memory_mib != worker.memory_mib
        or spec.threads != worker.threads
        or spec.temp_quota_mib != 2048
        or concurrency * (max(512, worker.memory_mib) + 256) > worker.budget_mib
    ):
        raise EngineUnavailable("worker postgres budget unavailable")


async def _settled[T](operation: Coroutine[Any, Any, T]) -> tuple[T, bool]:
    """Observe actual completion despite repeated parent cancellation."""
    pending = asyncio.create_task(operation)
    cancelled = False
    while not pending.done():
        try:
            await asyncio.shield(pending)
        except asyncio.CancelledError:
            cancelled = True
    if pending.cancelled():
        raise EngineCleanupFailed("worker postgres completion unconfirmed")
    return pending.result(), cancelled


@asynccontextmanager
async def open_reserved_worker_postgres(
    db: Database,
    settings: Settings,
    spec: SnapshotSpec,
    locator: WorkerPostgresLocator,
    *,
    timeout_s: float,
) -> AsyncIterator[WorkerPostgresRead]:
    """Reserve before source I/O, yield only a current verified locked snapshot.

    On successful body completion, revalidate the source while the actual
    source lock is still held. Caller must not publish until context exit has
    succeeded, and must perform its own current admission/lease/EOF checks.
    """
    _validate(settings, spec, locator, timeout_s)
    if os.getpid() != _PID or not _SLOT.acquire(blocking=False):
        raise EngineUnavailable("worker postgres reservation unavailable")
    prepared: PreparedPostgres | None = None
    manager: AbstractContextManager[duckdb.DuckDBPyConnection] | None = None
    conn: duckdb.DuckDBPyConnection | None = None
    native_closed = True
    safe = True
    cancelled = False
    try:
        current, _, _ = await _binding(
            db,
            settings,
            locator.tenant_id,
            locator.source_id,
            locator.config_version,
            locator.dataset_id,
        )
        if (
            current.native_identity != locator.native_identity
            or current.config.sslmode != "verify-full"
        ):
            raise EngineUnavailable("worker postgres binding unavailable")
        prepared, cancelled = await _settled(
            prepare_guarded(
                db,
                settings,
                locator.tenant_id,
                locator.source_id,
                locator.config_version,
                locator.dataset_id,
                timeout_s=timeout_s,
            )
        )
        if cancelled:
            raise asyncio.CancelledError()
        if (
            prepared.binding != current
            or prepared.binding.native_identity != locator.native_identity
            or prepared.guard is None
        ):
            raise EngineUnavailable("worker postgres binding unavailable")
        await verify_guarded_current(db, settings, prepared)
        manager = worker_snapshot(spec, postgres_mount=prepared)
        native_closed = False
        try:
            conn, cancelled = await _settled(asyncio.to_thread(manager.__enter__))
        except EngineCleanupFailed:
            raise
        except EngineUnavailable:
            # Factory guarantees actual close or a distinct cleanup failure.
            native_closed = True
            raise
        if cancelled:
            raise asyncio.CancelledError()
        await verify_guarded_current(db, settings, prepared)
        effective_timeout = (source_fallback_ms(prepared) - 5000) / 1000
        if not 0 < effective_timeout <= min(timeout_s, 30):
            raise EngineUnavailable("worker postgres timeout unavailable")
        yield WorkerPostgresRead(conn, effective_timeout)
        await verify_guarded_current(db, settings, prepared)
    finally:
        try:
            if conn is not None and manager is not None:
                try:
                    _, during_close = await _settled(
                        asyncio.to_thread(manager.__exit__, None, None, None)
                    )
                    cancelled = cancelled or during_close
                    native_closed = True
                except BaseException:
                    native_closed = False
                    raise EngineCleanupFailed("worker postgres native close unconfirmed") from None
            if prepared is not None:
                prepared.discard()
                if native_closed and prepared.guard is not None:
                    try:
                        _, during_guard = await _settled(prepared.guard.close())
                        cancelled = cancelled or during_guard
                        if not prepared.guard.closed:
                            raise EngineCleanupFailed("worker postgres guard close unconfirmed")
                    except BaseException:
                        safe = False
                        raise EngineCleanupFailed(
                            "worker postgres guard close unconfirmed"
                        ) from None
        finally:
            if native_closed and safe:
                _SLOT.release()
            else:
                _QUARANTINE.append((prepared, conn, manager))
        if cancelled:
            raise asyncio.CancelledError()
