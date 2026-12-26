"""Private future writer watchdog; no native operation or registry is wired.

The actual C owner must start the one fixed native writer through its owned
thread, with cooperative cancel checks before chunks/COMMIT, then hand that
owned Task to this monitor. Never accept arbitrary user tasks or SQL.
Interrupt and Task completion do not prove actual native connection close;
C's separately emitted real receipt is still required before control release.
"""

from __future__ import annotations

import asyncio
import threading
import time

import duckdb

from datafoundation.pipeline.sync_owned_guard import ReservedWriterAuthority
from datafoundation.store.lake_write_session import DedicatedRawWriterLock

from .lake_sync_initial import InitialFullWitness
from .lake_writer_lifecycle import InitialWriterUnconfirmed, ReservedInitialWriterLifecycle

_POLL_SECONDS = 0.1
_AUTHORITY_INTERVAL_SECONDS = 1.0
_AUTHORITY_TIMEOUT_SECONDS = 3.0


async def _join_actual[T](task: asyncio.Task[T]) -> bool:
    """Wait task completion without sending repeated cancellation to its owner."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    return cancelled


async def _current_authority(authority: ReservedWriterAuthority, deadline: float) -> None:
    remaining = min(_AUTHORITY_TIMEOUT_SECONDS, deadline - time.monotonic())
    if remaining <= 0:
        raise InitialWriterUnconfirmed()
    async with asyncio.timeout(remaining):
        await authority.verify()


async def _monitor_actual(
    owner: ReservedInitialWriterLifecycle,
    lock: DedicatedRawWriterLock,
    stop: asyncio.Event,
    deadline: float,
    native_cancel: threading.Event,
    authority: ReservedWriterAuthority | None = None,
) -> None:
    lease = owner._started.plan.lease
    next_authority = time.monotonic()
    while not stop.is_set():
        if native_cancel.is_set() or lease.lease_lost.is_set() or time.monotonic() >= deadline:
            raise InitialWriterUnconfirmed()
        # Actual same physical lock session, no reacquisition. This private
        # query actor is the only concurrent user of that control connection.
        await lock.assert_current()
        if authority is not None and time.monotonic() >= next_authority:
            # The spare metadata lane may be contended. Bound its real
            # acquisition/queries, fail closed and never hold over native I/O.
            await _current_authority(authority, deadline)
            next_authority = time.monotonic() + _AUTHORITY_INTERVAL_SECONDS
        if native_cancel.is_set() or lease.lease_lost.is_set() or time.monotonic() >= deadline:
            raise InitialWriterUnconfirmed()
        try:
            async with asyncio.timeout(_POLL_SECONDS):
                await stop.wait()
        except TimeoutError:
            continue


async def _await_owned_initial_writer(
    owner: ReservedInitialWriterLifecycle,
    lock: DedicatedRawWriterLock,
    connection: duckdb.DuckDBPyConnection,
    native: asyncio.Task[InitialFullWitness],
    native_cancel: threading.Event,
    *,
    authority: ReservedWriterAuthority | None = None,
) -> InitialFullWitness:
    """Observe an actual fixed owned thread; interrupt and join on any loss.

    This is not registered with a runtime. The reserved concrete
    native owner must create native via await_owned_thread around the fixed
    writer with cooperative checks, invoke owner._before_invocation first,
    and hold C's actual context until this method has returned/raised.
    A hung interrupt or native thread keeps this await and all charges alive.
    """
    if (
        type(owner) is not ReservedInitialWriterLifecycle
        or type(lock) is not DedicatedRawWriterLock
        or type(connection) is not duckdb.DuckDBPyConnection
        or not isinstance(native, asyncio.Task)
        or type(native_cancel) is not threading.Event
        or lock._key != owner._started.plan.key
        or lock._lease is not owner._started.plan.lease
        or not owner._invoked
        or owner._mount_close is not None
        or owner._interrupted
        or (
            authority is not None
            and (
                type(authority) is not ReservedWriterAuthority
                or authority.started is not owner._started.started
                or authority.ctx.db is not lock._db
                or authority.ctx.lease_lost is not owner._started.plan.lease.lease_lost
            )
        )
    ):
        # Invalid internal API use must not permit a C-context exit while a
        # handed-off trusted native Task still runs. Do not interrupt an
        # unverified connection; wait any supplied Task to actual completion.
        if isinstance(native, asyncio.Task):
            await _join_actual(native)
        raise InitialWriterUnconfirmed()
    timeout = owner._started.started.admission.definition.timeout_seconds
    if type(timeout) is not int or not 1 <= timeout <= 43200:
        await _join_actual(native)
        raise InitialWriterUnconfirmed()
    stop = asyncio.Event()
    deadline = time.monotonic() + timeout
    if authority is None:
        # Preserve the earlier reserved primitive-only test path. The real
        # owned coordinator always supplies its exact actual authority.
        monitor = asyncio.create_task(_monitor_actual(owner, lock, stop, deadline, native_cancel))
    else:
        monitor = asyncio.create_task(
            _monitor_actual(owner, lock, stop, deadline, native_cancel, authority)
        )
    interrupt: asyncio.Task[None] | None = None
    cancelled = False
    interrupted = False

    def signal_interrupt() -> None:
        nonlocal interrupted, interrupt
        interrupted = True
        owner._observe_interrupt_or_failure()
        native_cancel.set()
        if not native.done() and interrupt is None:
            # Dedicated actual interrupt; never run it on event loop or a
            # global lock. Even if it blocks, don't forget its thread.
            interrupt = asyncio.create_task(asyncio.to_thread(connection.interrupt))

    try:
        try:
            # The same trusted Event may already have been set by the owner
            # before the monitor runs. This must not authorize a late result.
            if native_cancel.is_set():
                signal_interrupt()
            done, _ = await asyncio.wait({native, monitor}, return_when=asyncio.FIRST_COMPLETED)
            if monitor in done:
                # Monitor only returns normally after stop; an early exit or
                # explicit lock/lease/timeout loss is never successful.
                signal_interrupt()
            if native in done and (native.cancelled() or native.exception() is not None):
                signal_interrupt()
        except asyncio.CancelledError:
            cancelled = True
            signal_interrupt()
        finally:
            # Never cancel the owner task, even if a transaction may have
            # committed. Actual native completion is required.
            if not native.done():
                if interrupted:
                    signal_interrupt()
                cancelled = await _join_actual(native) or cancelled
            stop.set()
            cancelled = await _join_actual(monitor) or cancelled
            if monitor.cancelled() or monitor.exception() is not None:
                signal_interrupt()
            if interrupt is not None:
                cancelled = await _join_actual(interrupt) or cancelled
                if interrupt.cancelled() or interrupt.exception() is not None:
                    owner._observe_interrupt_or_failure()
                    interrupted = True
            if cancelled:
                owner._observe_interrupt_or_failure()
                interrupted = True

        if native.cancelled() or native.exception() is not None:
            owner._observe_interrupt_or_failure()
            if cancelled:
                raise asyncio.CancelledError()
            raise InitialWriterUnconfirmed() from None
        result = native.result()
        # Even if native completed before the monitor observed the same
        # private Event (including after actual COMMIT), record interruption
        # while retaining the actual returned witness for reconciliation.
        if native_cancel.is_set():
            signal_interrupt()
        # A late genuine witness can aid reconciliation but is not authorized
        # output or proof of physical native closure.
        owner._observe_native_witness(result)
        if cancelled:
            raise asyncio.CancelledError()
        if interrupted:
            raise InitialWriterUnconfirmed()
        try:
            # Monitor has actually finished; no concurrent control query.
            # The same native Event still fences authorized return across the
            # final real guard check. Do not turn a late witness into rollback.
            if native_cancel.is_set():
                raise InitialWriterUnconfirmed()
            await lock.assert_current()
            if authority is not None:
                await _current_authority(authority, deadline)
            if (
                native_cancel.is_set()
                or owner._started.plan.lease.lease_lost.is_set()
                or time.monotonic() >= deadline
            ):
                raise InitialWriterUnconfirmed()
        except asyncio.CancelledError:
            owner._observe_interrupt_or_failure()
            raise
        except Exception:
            owner._observe_interrupt_or_failure()
            raise InitialWriterUnconfirmed() from None
        return result
    except BaseException:
        owner._observe_interrupt_or_failure()
        raise
