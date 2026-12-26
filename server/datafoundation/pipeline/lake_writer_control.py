"""Private bound raw writer control receipt adapter, source-only/unregistered.

Binds the actual leased initial start and exact lifecycle to the actual held
raw lock. Only C's genuine matching native close receipt allows the control
close. No caller booleans, no stale closed-state proof, no metadata publish.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from datafoundation.config import Role, Settings
from datafoundation.engine.lake_writer_lifecycle import (
    ReservedInitialWriterLifecycle,
    _ControlCloseObservation,
    _MountCloseObservation,
)
from datafoundation.jobs.registry import JobContext
from datafoundation.pipeline.sync_admission import verify_initial_sync_read
from datafoundation.pipeline.sync_initial_run import _check_started
from datafoundation.store.lake_write_lock import LakeWriteLockUnavailable
from datafoundation.store.lake_write_session import (
    DedicatedRawWriterLock,
    LakeWriteLockCleanupUnconfirmed,
    LakeWriteLockLost,
    _BoundControlIdentity,
)


@dataclass(frozen=True, repr=False)
class BoundRawWriterControl:
    owner: ReservedInitialWriterLifecycle = field(repr=False)
    lock: DedicatedRawWriterLock = field(repr=False)
    _binding: _BoundControlIdentity = field(repr=False)


async def bind_reserved_raw_writer_control(
    ctx: JobContext,
    settings: Settings,
    owner: ReservedInitialWriterLifecycle,
    lock: DedicatedRawWriterLock,
) -> BoundRawWriterControl:
    """Real current durable start/lease and exact actual held physical guard."""
    if (
        type(ctx) is not JobContext
        or settings.role is not Role.WORKER
        or settings.tier != 2
        or type(owner) is not ReservedInitialWriterLifecycle
        or type(lock) is not DedicatedRawWriterLock
        or owner._native_application is not None
        or owner._invoked
        or owner._interrupted
        or owner._mount_close is not None
        or owner._control_close is not None
    ):
        raise LakeWriteLockUnavailable()
    started = owner._started.started
    plan = owner._started.plan
    if (
        ctx.db is not lock._db
        or ctx.job.id != started.admission.job_id
        or ctx.job.tenant_id != started.admission.tenant
        or ctx.job.target_id != started.admission.sync_id
        or ctx.job.attempts != started.admission.job_attempt
        or ctx.lease_lost is not plan.lease.lease_lost
        or lock._key != plan.key
        or lock._lease is not plan.lease
    ):
        raise LakeWriteLockUnavailable()
    await _check_started(ctx, started)
    await verify_initial_sync_read(ctx, settings, started.admission)
    binding = _BoundControlIdentity(
        owner._owner_token, lock._guard_token, started.id, plan.key, plan.lease
    )
    await lock._bind_owner(binding)
    return BoundRawWriterControl(owner, lock, binding)


async def _await_close(
    task: asyncio.Task[None],
) -> bool:
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    return cancelled


async def close_bound_raw_writer_control(bound: BoundRawWriterControl) -> None:
    """Actual C receipt precedes actual raw unlock/close and one-time receipt."""
    if type(bound) is not BoundRawWriterControl:
        raise LakeWriteLockUnavailable()
    owner, lock, binding = bound.owner, bound.lock, bound._binding
    receipt = owner._mount_close
    if (
        type(owner) is not ReservedInitialWriterLifecycle
        or type(lock) is not DedicatedRawWriterLock
        or type(receipt) is not _MountCloseObservation
        or receipt.owner_token is not owner._owner_token
        or receipt.attempt_id != owner._started.started.id
        or receipt.native_application != owner._native_application
        or owner._control_close is not None
        or binding.owner_token is not owner._owner_token
        or binding.attempt_id != owner._started.started.id
        or binding.guard_token is not lock._guard_token
        or binding.lease is not owner._started.plan.lease
        or lock._owner_binding is not binding
    ):
        raise LakeWriteLockUnavailable()
    cancelled = False
    lost = False
    try:
        await lock.assert_current()
    except asyncio.CancelledError:
        cancelled = True
        owner._observe_interrupt_or_failure()
    except Exception:
        lost = True
        owner._observe_interrupt_or_failure()

    # C has already emitted its real closure observation. Keep waiting even
    # after repeated caller cancellation while acquiring/closing the control.
    task = asyncio.create_task(lock._close_bound_after_native(binding))
    cancelled = await _await_close(task) or cancelled
    try:
        task.result()
    except asyncio.CancelledError:
        cancelled = True
        owner._observe_interrupt_or_failure()
    except LakeWriteLockLost:
        lost = True
        owner._observe_interrupt_or_failure()
    except BaseException:
        owner._observe_interrupt_or_failure()
        raise
    if cancelled:
        owner._observe_interrupt_or_failure()
    try:
        facts = lock._consume_cleanup_facts(binding)
    except LakeWriteLockCleanupUnconfirmed:
        owner._observe_interrupt_or_failure()
        raise
    if not facts.clean_unlock:
        lost = True
        owner._observe_interrupt_or_failure()
    # Only exact one-use facts from THIS actual same-raw close can produce
    # the typed lifecycle receipt. Never construct it from _closed.
    owner._observe_control_close(_ControlCloseObservation(binding.owner_token, binding.attempt_id))
    if cancelled:
        raise asyncio.CancelledError()
    if lost:
        raise LakeWriteLockLost()
