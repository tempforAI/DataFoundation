"""Reserved real initial native owner, not a registered writer or publisher.

The independent queue lease, per-table control lock, durable start, real C
mount, actual native/interrupt Task joins and both closure receipts must be
observed, then current authority rechecked. Any ambiguity after attempting
the durable start is explicit reconciliation, never automatic retry, cleanup
of a native table, metadata publication or terminal job success.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from threading import Event
from uuid import UUID

from datafoundation.config import Settings
from datafoundation.engine.factory import SnapshotSpec
from datafoundation.engine.lake_mount import _open_reserved_initial_writer_lake
from datafoundation.engine.lake_sync_initial import InitialFullWitness, create_initial_full
from datafoundation.engine.lake_writer_lifecycle import (
    Disposition,
    InitialWriterUnconfirmed,
    ReservedInitialWriterLifecycle,
)
from datafoundation.engine.lake_writer_monitor import _await_owned_initial_writer, _join_actual
from datafoundation.engine.worker import await_owned_thread
from datafoundation.jobs.registry import JobContext
from datafoundation.pipeline.lake_writer_control import (
    BoundRawWriterControl,
    bind_reserved_raw_writer_control,
    close_bound_raw_writer_control,
)
from datafoundation.pipeline.raw_initial_writer_plan import (
    bind_committed_initial_start,
    build_raw_initial_writer_plan,
)
from datafoundation.pipeline.sync_admission import SyncAdmissionInvalid
from datafoundation.pipeline.sync_initial_attempt import (
    StartedInitialSync,
    record_initial_full_start,
)
from datafoundation.pipeline.sync_owned_continuation import (
    _issue_owned_continuation,
    _OwnedInitialContinuation,
)
from datafoundation.pipeline.sync_owned_guard import ReservedWriterAuthority
from datafoundation.pipeline.sync_reader import CompleteSyncInput
from datafoundation.pipeline.sync_writer_epoch import verify_reserved_initial_writer_epoch
from datafoundation.store.lake_prepare import PreparedLakeCatalog, prepare_local_lake
from datafoundation.store.lake_write_session import (
    DedicatedRawWriterLock,
    acquire_reserved_raw_sync_lock,
)

_AUTHORITY_TIMEOUT_SECONDS = 3.0

# Keep actual ownership alive if a C mount has no genuine close receipt or
# an actual control close could not be confirmed. No automatic replacement.
_QUARANTINED_OWNERS: list[
    tuple[
        DedicatedRawWriterLock,
        PreparedLakeCatalog | None,
        ReservedInitialWriterLifecycle | None,
        BoundRawWriterControl | None,
    ]
] = []


async def _verify_epoch(ctx: JobContext, settings: Settings, source: CompleteSyncInput) -> None:
    async with asyncio.timeout(_AUTHORITY_TIMEOUT_SECONDS):
        await verify_reserved_initial_writer_epoch(ctx, settings, source.admission)


async def _verify_authority(authority: ReservedWriterAuthority) -> None:
    async with asyncio.timeout(_AUTHORITY_TIMEOUT_SECONDS):
        await authority.verify()


async def _close_never_bound(
    lock: DedicatedRawWriterLock, prepared: PreparedLakeCatalog | None
) -> None:
    # Only the local path before any C context was entered and before any
    # actual control owner binding can reach here. Never use this helper
    # to manufacture closure of a possibly invoked C/native owner.
    if lock._owner_binding is not None:
        raise InitialWriterUnconfirmed()

    async def cleanup() -> None:
        if prepared is not None:
            await prepared.aclose(native_closed=True)
        await lock.close_unused()

    task = asyncio.create_task(cleanup())
    cancelled = await _join_actual(task)
    task.result()
    if cancelled:
        raise asyncio.CancelledError()


async def run_reserved_owned_initial_full(
    ctx: JobContext, settings: Settings, spec: SnapshotSpec, source: CompleteSyncInput
) -> _OwnedInitialContinuation:
    """Trusted bounded first native run; returns internal witness only."""
    plan = build_raw_initial_writer_plan(ctx, settings, spec, source)
    original = source.admission
    definition = replace(original.definition, tenant_id=UUID(str(original.tenant)))
    if definition.digest() != original.definition.digest():
        raise SyncAdmissionInvalid()
    await _verify_epoch(ctx, settings, source)
    lock = await acquire_reserved_raw_sync_lock(ctx.db, settings, plan.key, plan.lease)
    start_attempted = False
    started: StartedInitialSync | None = None
    owner: ReservedInitialWriterLifecycle | None = None
    bound: BoundRawWriterControl | None = None
    prepared: PreparedLakeCatalog | None = None
    authority: ReservedWriterAuthority | None = None
    witness: InitialFullWitness | None = None
    failure: BaseException | None = None
    try:
        await lock.assert_current()
        await _verify_epoch(ctx, settings, source)
        # A lost/cancelled DB commit response may conceal a durable start.
        # Never try another native run even when this await does not return.
        start_attempted = True
        started = await record_initial_full_start(ctx, settings, source)
        owner = ReservedInitialWriterLifecycle(bind_committed_initial_start(plan, started))
        authority = ReservedWriterAuthority(ctx, settings, started)
        await _verify_authority(authority)
        await lock.assert_current()
        # Metadata-only prepared handle, before binding any C native owner.
        prepared = await prepare_local_lake(
            ctx.db, settings, original.tenant, intent="open", reserved_native_test=True
        )
        await _verify_authority(authority)
        bound = await bind_reserved_raw_writer_control(ctx, settings, owner, lock)
        await _verify_authority(authority)
        async with _open_reserved_initial_writer_lake(spec, prepared, owner) as connection:
            await _verify_authority(authority)
            await lock.assert_current()
            native_cancel = Event()
            owner._before_invocation()
            native = asyncio.create_task(
                await_owned_thread(
                    create_initial_full,
                    connection,
                    definition,
                    source.rows,
                    dataset_id=started.target_dataset_id,
                    sync_id=UUID(str(original.sync_id)),
                    run_id=UUID(str(original.run_id)),
                    eof=True,
                    cancel=native_cancel,
                )
            )
            witness = await _await_owned_initial_writer(
                owner, lock, connection, native, native_cancel, authority=authority
            )
    except BaseException as exc:
        failure = exc
        if owner is not None:
            owner._observe_interrupt_or_failure()

    # C context has already awaited its actual native close. Only its own
    # genuine receipt permits a real bound raw close; an exception or a
    # missing nonce is not closure evidence, even when no native was opened.
    try:
        if (
            bound is not None
            and owner is not None
            and (owner._mount_close is not None or owner._mount_never_opened is not None)
        ):
            await close_bound_raw_writer_control(bound)
        elif bound is None and lock._owner_binding is None:
            await _close_never_bound(lock, prepared)
        else:
            raise InitialWriterUnconfirmed()
    except BaseException as exc:
        # A real control receipt can accompany Lost after a verified
        # physical close. That remains reconciliation, not an unknown slot.
        bound_closed = owner is not None and owner._control_close is not None
        unused_closed = bound is None and lock._owner_binding is None and lock._closed
        if not (bound_closed or unused_closed):
            _QUARANTINED_OWNERS.append((lock, prepared, owner, bound))
        if owner is not None:
            owner._observe_interrupt_or_failure()
        # Never turn a caller cancellation into a successful native result.
        if not isinstance(failure, asyncio.CancelledError):
            failure = exc

    if failure is not None:
        if isinstance(failure, asyncio.CancelledError):
            raise failure
        if not start_attempted and isinstance(failure, SyncAdmissionInvalid):
            raise failure
        raise InitialWriterUnconfirmed() from None
    if (
        started is None
        or owner is None
        or authority is None
        or witness is None
        or owner._witness is not witness
        or owner.disposition is not Disposition.INTERNAL_WITNESS_RECHECK_REQUIRED
    ):
        raise InitialWriterUnconfirmed()
    try:
        # Both actual close receipts exist, not merely caller booleans.
        await _verify_authority(authority)
    except asyncio.CancelledError:
        owner._observe_interrupt_or_failure()
        raise
    except Exception:
        owner._observe_interrupt_or_failure()
        raise InitialWriterUnconfirmed() from None
    # No dataset/ACL/job/queue write and no new capability is authorized here.
    return _issue_owned_continuation(owner, witness)
