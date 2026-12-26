"""Reserved C2a: actual B EOF then C read-only observation under a live raw guard.

Unlike the detached C1 observation, this private context retains the actual
new-lease physical raw owner until the caller exits. It exposes only bounded
read facts and a fresh-check callable, never the raw lock or a close method.
No START, durable journal, native write, publication, registry or authorization
to call a writer. Python-private state is not a security boundary against
privileged in-process code. Nonparticipating writers are not fenced.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from datafoundation.config import Role, Settings
from datafoundation.engine.lake_mount import _open_reserved_initial_publication_reader
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.engine.worker import await_owned_thread
from datafoundation.jobs.errors import LeaseLost
from datafoundation.jobs.registry import JobContext
from datafoundation.pipeline.sync_admission import SyncAdmissionInvalid
from datafoundation.pipeline.sync_existing_full_admission import (
    ExistingFullAdmission,
    _assert_db_lease,
    _prepare_tx,
)
from datafoundation.pipeline.sync_existing_full_carrier import _claim_existing_full_input
from datafoundation.pipeline.sync_existing_full_prior import (
    ExistingPriorUnconfirmed,
    _fresh,
    _observe_prior,
    _ObservedExistingInitial,
)
from datafoundation.pipeline.sync_existing_full_reader import (
    ExistingFullInput,
    read_existing_full_source,
)
from datafoundation.pipeline.sync_initial_publish import _close_control
from datafoundation.store.lake_prepare import PreparedLakeCatalog, prepare_local_lake
from datafoundation.store.lake_write_lock import RawLakeWriterKey
from datafoundation.store.lake_write_session import (
    DedicatedRawWriterLock,
    RawSyncLease,
    acquire_reserved_raw_sync_lock,
)


@dataclass(frozen=True, repr=False, eq=False)
class _HeldExistingPrior:
    """Private in-context read facts, with no raw session or write capability."""

    source: ExistingFullInput = field(repr=False)
    prior: _ObservedExistingInitial = field(repr=False)
    _check: Callable[[], Awaitable[None]] = field(repr=False)

    async def _verify_current(self) -> None:
        # This checks current metadata/ACL/epoch/DB lease and the exact same
        # physically held guard, NOT a new native reread or a global pin lock.
        await self._check()


# The context alone owns all real close operations. In particular an unknown
# C exit never yields to an outside caller that could mistakenly refund the
# raw session. Keep strong references when native or control close is unknown.
_QUARANTINED_HELD_PRIOR: list[tuple[DedicatedRawWriterLock, PreparedLakeCatalog | None]] = []


async def _same_guard_current(
    ctx: JobContext,
    settings: Settings,
    admitted: ExistingFullAdmission,
    lock: DedicatedRawWriterLock,
    key: RawLakeWriterKey,
    lease: RawSyncLease,
) -> None:
    if (
        type(lock) is not DedicatedRawWriterLock
        or lock._db is not ctx.db
        or lock._key != key
        or lock._lease is not lease
        or lease.lease_lost is not ctx.lease_lost
        or lock._owner_binding is not None
    ):
        raise ExistingPriorUnconfirmed()
    # assert_current opens another tenant check; only call OUTSIDE the
    # metadata transaction. Within it inspect the actual same physical guard
    # from this Tx, after Stage A takes the current tenant/job/target locks.
    await lock.assert_current()
    async with asyncio.timeout(3):
        async with ctx.tenant() as tx:
            current = await _prepare_tx(
                ctx, settings, tx, admitted.tenant, admitted.sync_id, admitted.run_id
            )
            if current != admitted:
                raise SyncAdmissionInvalid("sync_source_changed")
            await lock._assert_reserved_publication_held(tx)
            # The physical observation takes time; DB clock can expire even
            # while a SHARE lock prevents changes. Check actual lease again.
            await _assert_db_lease(ctx, tx, admitted.tenant, admitted.sync_id, admitted.run_id)
            ctx.ensure_lease()
    await lock.assert_current()


@asynccontextmanager
async def _observe_existing_prior_held(
    ctx: JobContext,
    settings: Settings,
    worker: WorkerSnapshotSettings,
    admitted: ExistingFullAdmission,
) -> AsyncIterator[_HeldExistingPrior]:
    """Trusted coordinator owns B, prior C reader, and one raw lock lifetime.

    No caller-constructed ExistingFullInput/observation is accepted. The
    raw owner is still unbound and physically held when read facts are
    yielded. This context only checks read facts; a separately approved
    START/writer would need new integration in the owner, not the output.
    """
    if (
        type(ctx) is not JobContext
        or settings.role is not Role.WORKER
        or settings.tier != 2
        or settings.deploy_mode != "single"
        or type(worker) is not WorkerSnapshotSettings
        or worker.data_dir != Path(settings.data_dir)
        or type(admitted) is not ExistingFullAdmission
        or ctx.job.kind != "sync_run"
        or admitted.tenant != ctx.job.tenant_id
        or admitted.job_id != ctx.job.id
        or admitted.sync_id != ctx.job.target_id
        or admitted.job_attempt != ctx.job.attempts
        or ctx.job.payload != {"run_id": str(admitted.run_id)}
        or admitted.definition.mode != "full"
        or admitted.definition.primary_key
        or admitted.definition.initial_window is not None
        or admitted.definition.cursor_source_id is not None
        or admitted.history.run_id == admitted.run_id
        or admitted.history.job_id == admitted.job_id
    ):
        raise ExistingPriorUnconfirmed()
    try:
        # This actual B invocation already proves fixed guarded SQL, bounded
        # EOF, source native/interrupt owner join, actual physical source
        # cleanup, and current authority. Do not accept an exported dataclass
        # supplied by another caller as proof of a completed source read.
        source = await read_existing_full_source(ctx, settings, worker, admitted)
        source = _claim_existing_full_input(ctx, settings, source)
        if (
            type(source) is not ExistingFullInput
            or source.admission is not admitted
            or type(source.rows) is not tuple
            or len(source.rows) > min(10_000, admitted.plan.max_rows)
            or len(source.rows) * len(admitted.names) > 100_000
            or type(source.retained_bytes) is not int
            or not 0 <= source.retained_bytes <= 8 * 1024 * 1024
            or bool(source.rows) != bool(source.retained_bytes)
        ):
            raise ExistingPriorUnconfirmed()
        await _fresh(ctx, settings, admitted)
        spec = worker.task(ctx.job.tenant_id, ctx.job.id, preload=("postgres", "ducklake"))
        key = RawLakeWriterKey(admitted.tenant, admitted.definition.target_name)
        lease = RawSyncLease(
            admitted.tenant,
            admitted.job_id,
            admitted.sync_id,
            admitted.run_id,
            admitted.job_attempt,
            ctx.job.locked_by,
            admitted.sync_updated_at,
            ctx.lease_lost,
        )
        lock = await acquire_reserved_raw_sync_lock(ctx.db, settings, key, lease, timeout_s=5)
    except (asyncio.CancelledError, LeaseLost, SyncAdmissionInvalid):
        raise
    except Exception:
        raise ExistingPriorUnconfirmed() from None

    prepared: PreparedLakeCatalog | None = None
    entered = False
    reader_closed = False
    active = False
    failure: BaseException | None = None
    observation: _ObservedExistingInitial | None = None

    # Only the context-owning task may check: no detached task can race
    # the final close through a retained callable.
    owner_task = asyncio.current_task()

    async def check_current() -> None:
        if not active or owner_task is None or asyncio.current_task() is not owner_task:
            raise ExistingPriorUnconfirmed()
        await _same_guard_current(ctx, settings, admitted, lock, key, lease)
        if not active:
            raise ExistingPriorUnconfirmed()

    try:
        await _same_guard_current(ctx, settings, admitted, lock, key, lease)
        prepared = await prepare_local_lake(
            ctx.db, settings, admitted.tenant, intent="open", reserved_native_test=True
        )
        await _same_guard_current(ctx, settings, admitted, lock, key, lease)
        entered = True
        async with _open_reserved_initial_publication_reader(spec, prepared) as connection:
            try:
                # Direct native re-attestation under this exact guard. Owned
                # thread joins before physical C exit even on timeout; no
                # second owner/refund while the native read is in progress.
                async with asyncio.timeout(30):
                    observation = await await_owned_thread(_observe_prior, connection, admitted)
            except Exception:
                # Permit actual normal C cleanup on pin/identity/read failure,
                # but never yield an invalid or partial observation.
                observation = None
        reader_closed = True
        if observation is None:
            raise ExistingPriorUnconfirmed()
        await _same_guard_current(ctx, settings, admitted, lock, key, lease)

        # Native is closed; the physical raw advisory owner is still the
        # same unbound dedicated session. No raw handle is yielded. The
        # check callable remains valid only within this context.
        active = True
        yield _HeldExistingPrior(source, observation, check_current)
        await check_current()
    except BaseException as exc:
        failure = exc
    finally:
        active = False

    cleanup_cancelled = False
    if entered and not reader_closed:
        _QUARANTINED_HELD_PRIOR.append((lock, prepared))
    else:
        try:
            cleanup_cancelled = await _close_control(lock, prepared, entered=entered)
        except BaseException as exc:
            if not lock._closed:
                _QUARANTINED_HELD_PRIOR.append((lock, prepared))
            if isinstance(exc, asyncio.CancelledError):
                cleanup_cancelled = True
            if failure is None:
                failure = exc
    if isinstance(failure, asyncio.CancelledError) or cleanup_cancelled:
        raise asyncio.CancelledError()
    if isinstance(failure, (LeaseLost, SyncAdmissionInvalid)):
        raise failure
    if failure is not None:
        raise ExistingPriorUnconfirmed() from None
    # No held-guard check is possible after actual release. A final current
    # metadata recheck is useful, but cannot attest current native contents.
    await _fresh(ctx, settings, admitted)
