"""Reserved complete source reader for an existing full sync, no target writes.

Only one actual current admission and its fixed guarded source statement can
produce a result. Return only after native ownership, source guard and
physical close have succeeded, then independently recheck current authority.
This is not an initial-input adapter, a registered worker or a publisher.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import duckdb
from sqlglot import exp, parse_one
from sqlglot.errors import ParseError

from datafoundation.config import Role, Settings
from datafoundation.engine.lake_sync_append import _cell
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.engine.worker import await_owned_thread
from datafoundation.engine.worker_postgres import (
    WorkerPostgresLocator,
    WorkerPostgresRead,
    open_reserved_worker_postgres,
)
from datafoundation.jobs.errors import LeaseLost
from datafoundation.jobs.registry import JobContext
from datafoundation.pipeline.sync_admission import SyncAdmissionInvalid
from datafoundation.pipeline.sync_existing_full_admission import (
    ExistingFullAdmission,
    verify_existing_full_admission,
)
from datafoundation.pipeline.sync_existing_full_carrier import _issue_after_reader_close

_MAX_ROWS = 10_000
_MAX_CELLS = 100_000
_MAX_BYTES = 8 * 1024 * 1024
_AUTHORITY_TIMEOUT = 3.0
_AUTHORITY_INTERVAL = 1.0
_LOCAL_POLL = 0.05


@dataclass(frozen=True, repr=False)
class ExistingFullInput:
    admission: ExistingFullAdmission = field(repr=False)
    rows: tuple[tuple[object, ...], ...] = field(repr=False)
    retained_bytes: int


@dataclass(frozen=True, repr=False)
class _Collected:
    rows: tuple[tuple[object, ...], ...] = field(repr=False)
    retained_bytes: int
    _issued: threading.Event = field(
        default_factory=threading.Event, init=False, repr=False, compare=False
    )

    def _mark_issued(self) -> None:
        if self._issued.is_set():
            raise _unavailable()
        self._issued.set()


def _unavailable() -> SyncAdmissionInvalid:
    return SyncAdmissionInvalid("sync_existing_full_source_unavailable")


def _plan(admitted: ExistingFullAdmission) -> None:
    """Exact existing-full admission must carry the actual cap+1 rewrite."""
    if type(admitted) is not ExistingFullAdmission:
        raise _unavailable()
    definition, plan = admitted.definition, admitted.plan
    names = tuple(c.source_name for c in definition.columns)
    if (
        definition.mode != "full"
        or definition.primary_key
        or definition.initial_window is not None
        or definition.cursor_source_id is not None
        or definition.tenant_id != admitted.tenant
        or admitted.binding.tenant != admitted.tenant
        or admitted.binding.dataset != definition.source_id
        or admitted.history.target_id == definition.source_id
        or not names
        or names != admitted.names
        or len(set(names)) != len(names)
        or type(plan.max_rows) is not int
        or not 1 <= plan.max_rows == min(_MAX_ROWS, definition.max_rows_per_run)
        or len(plan.datasets) != 1
        or plan.visible_relations
        or len(plan.output_masks) != len(names)
        or any(plan.output_masks)
        or set(plan.referenced_columns) != {(plan.datasets[0], n, "visible") for n in names}
    ):
        raise _unavailable()
    # The admission builds its own no-LIMIT SELECT; gateway adds cap+1.
    # A smaller caller/page LIMIT could make EOF falsely look complete.
    try:
        root = parse_one(plan.sql, read="duckdb", error_message_context=0)
        limit = root.args.get("limit")
        value = limit.expression if isinstance(limit, exp.Limit) else None
        if (
            type(root) is not exp.Select
            or root.args.get("offset") is not None
            or type(value) is not exp.Literal
            or value.is_string
            or value.this != str(plan.max_rows + 1)
        ):
            raise _unavailable()
    except (ParseError, TypeError, ValueError, AttributeError):
        raise _unavailable() from None


async def _verify(
    ctx: JobContext,
    settings: Settings,
    admitted: ExistingFullAdmission,
    *,
    deadline: float | None = None,
) -> None:
    timeout = _AUTHORITY_TIMEOUT
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
    if timeout <= 0:
        raise SyncAdmissionInvalid("sync_source_timeout")
    try:
        async with asyncio.timeout(timeout):
            await verify_existing_full_admission(ctx, settings, admitted)
    except TimeoutError:
        raise _unavailable() from None
    ctx.ensure_lease()
    if deadline is not None and time.monotonic() >= deadline:
        raise SyncAdmissionInvalid("sync_source_timeout")


def _read_complete(
    read: WorkerPostgresRead,
    admitted: ExistingFullAdmission,
    canceled: threading.Event,
    deadline: float,
) -> _Collected:
    """One actual exclusively owned root connection, no distinct child cursor."""
    if (
        type(read) is not WorkerPostgresRead
        or type(read.connection) is not duckdb.DuckDBPyConnection
        or type(admitted) is not ExistingFullAdmission
        or not 0 < read.effective_timeout_s <= 30
        or type(canceled) is not threading.Event
    ):
        raise _unavailable()
    _plan(admitted)
    con = read.connection
    stop = threading.Event()
    retained: list[tuple[object, ...]] = []
    owned_bytes = 0
    cells = 0

    def check() -> None:
        if canceled.is_set():
            raise _unavailable()
        if time.monotonic() >= deadline:
            raise SyncAdmissionInvalid("sync_source_timeout")

    def interrupt() -> None:
        while not stop.wait(0.01):
            if canceled.is_set() or time.monotonic() >= deadline:
                try:
                    con.interrupt()
                except duckdb.Error:
                    # No receipt: the owning coroutine still waits for
                    # actual query completion and context-owned close.
                    return

    watcher = threading.Thread(
        target=interrupt, name="df-existing-full-source-interrupt", daemon=True
    )
    started = False
    try:
        watcher.start()
        started = True
        check()
        con.execute(admitted.plan.sql, dict(admitted.plan.parameters))
        description = con.description
        if description is None or tuple(c[0] for c in description) != admitted.names:
            raise SyncAdmissionInvalid("sync_source_changed")
        while True:
            check()
            row = con.fetchone()
            if row is None:
                break  # Genuine EOF of the fixed statement and cap+1 sentinel.
            if (
                type(row) is not tuple
                or len(retained) >= admitted.plan.max_rows
                or len(row) != len(admitted.definition.columns)
            ):
                raise SyncAdmissionInvalid("sync_source_too_large")
            cells += len(row)
            if cells > _MAX_CELLS:
                raise SyncAdmissionInvalid("sync_source_too_large")
            wire_bound = sum(
                _cell(v, c.engine_type)
                for v, c in zip(row, admitted.definition.columns, strict=True)
            )
            # Conservative retained object and container allowance, never
            # a source-wire or cgroup assertion. No web/string conversion.
            owned_bytes += max(
                wire_bound,
                sys.getsizeof(row) + sum(sys.getsizeof(v) for v in row) + 64,
            )
            retained.append(row)
            if owned_bytes + sys.getsizeof(retained) > _MAX_BYTES:
                raise SyncAdmissionInvalid("sync_source_too_large")
        check()
        result = tuple(retained)
        if result:
            owned_bytes += sys.getsizeof(result)
        if owned_bytes + sys.getsizeof(retained) > _MAX_BYTES:
            raise SyncAdmissionInvalid("sync_source_too_large")
        return _Collected(result, owned_bytes)
    except SyncAdmissionInvalid:
        raise
    except (duckdb.Error, ValueError, TypeError, OverflowError):
        raise _unavailable() from None
    finally:
        stop.set()
        if started:
            # Never return/exit the owned context if an interrupt thread
            # remains active. Root native close belongs to that context.
            watcher.join()


async def _join[T](task: asyncio.Task[T]) -> bool:
    """Wait the actual owner despite repeated caller cancellation."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    return cancelled


async def _monitor(
    ctx: JobContext,
    settings: Settings,
    admitted: ExistingFullAdmission,
    stop: asyncio.Event,
    canceled: threading.Event,
    deadline: float,
) -> None:
    # There is no claim of instantaneous cross-database fencing. Independent
    # short observations reject actual current mismatch/expiry while active.
    next_check = time.monotonic()
    try:
        while not stop.is_set():
            ctx.ensure_lease()
            now = time.monotonic()
            if now >= deadline:
                raise SyncAdmissionInvalid("sync_source_timeout")
            if now >= next_check:
                await _verify(ctx, settings, admitted, deadline=deadline)
                next_check = time.monotonic() + _AUTHORITY_INTERVAL
            try:
                async with asyncio.timeout(_LOCAL_POLL):
                    await stop.wait()
            except TimeoutError:
                continue
    except BaseException:
        canceled.set()
        raise


async def _owned_read(
    ctx: JobContext,
    settings: Settings,
    admitted: ExistingFullAdmission,
    read: WorkerPostgresRead,
) -> _Collected:
    if type(read) is not WorkerPostgresRead or not 0 < read.effective_timeout_s <= 30:
        raise _unavailable()
    deadline = time.monotonic() + read.effective_timeout_s
    canceled, stop = threading.Event(), asyncio.Event()

    async def lease_signal() -> None:
        # Even when the authority monitor awaits actual DB I/O, observe the
        # exact queue lease event on the event loop and signal the root query.
        await ctx.lease_lost.wait()
        canceled.set()

    authority = asyncio.create_task(_monitor(ctx, settings, admitted, stop, canceled, deadline))
    local_lease = asyncio.create_task(lease_signal())
    native = asyncio.create_task(
        await_owned_thread(_read_complete, read, admitted, canceled, deadline)
    )
    caller_cancelled = False
    try:
        try:
            done, _ = await asyncio.wait(
                {native, authority, local_lease}, return_when=asyncio.FIRST_COMPLETED
            )
            if authority in done or local_lease in done:
                canceled.set()
        except asyncio.CancelledError:
            caller_cancelled = True
            canceled.set()
        finally:
            # If the first completion was a guard or caller loss, always
            # join actual native work. Do not close its connection early.
            if not native.done():
                canceled.set()
                caller_cancelled = await _join(native) or caller_cancelled
            stop.set()
            caller_cancelled = await _join(authority) or caller_cancelled
            if not local_lease.done():
                local_lease.cancel()

            # Joining our own explicitly cancelled lease waiter adds no
            # external cancellation signal. Only cancellation of this parent
            # during the wait is relevant; gather makes child cancellation
            # an ordinary result rather than an exception.
            async def join_lease() -> None:
                await asyncio.gather(local_lease, return_exceptions=True)

            waiter = asyncio.create_task(join_lease())
            caller_cancelled = await _join(waiter) or caller_cancelled
            waiter.result()
        if caller_cancelled:
            raise asyncio.CancelledError()
        if ctx.lease_lost.is_set():
            raise LeaseLost(str(ctx.job.id))
        if authority.cancelled():
            raise _unavailable()
        error = authority.exception()
        if error is not None:
            if isinstance(error, (LeaseLost, SyncAdmissionInvalid)):
                raise error
            raise _unavailable()
        if native.cancelled():
            raise _unavailable()
        result = native.result()
        if canceled.is_set():
            raise _unavailable()
        await _verify(ctx, settings, admitted, deadline=deadline)
        if canceled.is_set():
            raise _unavailable()
        return result
    finally:
        # Observe failure of either actual task even when a simultaneous
        # caller/authority failure takes precedence over its result.
        for task in (native, authority):
            if task.done() and not task.cancelled():
                task.exception()


async def read_existing_full_source(
    ctx: JobContext,
    settings: Settings,
    worker: WorkerSnapshotSettings,
    admitted: ExistingFullAdmission,
) -> ExistingFullInput:
    """Actual EOF carrier only, no lake writer/start/terminal/registration."""
    if (
        type(ctx) is not JobContext
        or type(worker) is not WorkerSnapshotSettings
        or settings.role is not Role.WORKER
        or settings.tier != 2
        or settings.deploy_mode != "single"
        or worker.data_dir != Path(settings.data_dir)
        or type(admitted) is not ExistingFullAdmission
        or admitted.tenant != ctx.job.tenant_id
        or ctx.job.kind != "sync_run"
        or admitted.sync_id != ctx.job.target_id
        or admitted.job_id != ctx.job.id
        or admitted.job_attempt != ctx.job.attempts
    ):
        raise _unavailable()
    _plan(admitted)
    await _verify(ctx, settings, admitted)
    binding = admitted.binding
    locator = WorkerPostgresLocator(
        binding.tenant, binding.source, binding.dataset, binding.version, binding.native_identity
    )
    spec = worker.task(ctx.job.tenant_id, ctx.job.id, preload=("postgres",))
    async with open_reserved_worker_postgres(
        ctx.db, settings, spec, locator, timeout_s=min(30, admitted.definition.timeout_seconds)
    ) as read:
        await _verify(ctx, settings, admitted)
        result = await _owned_read(ctx, settings, admitted, read)
        await _verify(ctx, settings, admitted)
    # Context success includes real root native, guard and spill cleanup.
    # No result/partial EOF is minted on any unconfirmed physical exit.
    await _verify(ctx, settings, admitted)
    return _issue_after_reader_close(ctx, settings, admitted, result)
