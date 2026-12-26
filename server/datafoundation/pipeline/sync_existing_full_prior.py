"""Reserved first-subsequent full prior native observation, no write authority.

The Stage A admission and historical 0021/0022 receipt are only expected
metadata. Reacquire the actual new-run raw guard and observe the real current
initial native snapshot on the owned read-only C path. The closed observation
is not an owned writer carrier, durable START, publication or permission to
reuse the guard. Unparticipating writers/maintenance/rotation are not fenced
by this reserved table lock. No product registry or user-controlled SQL.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from pathlib import Path
from uuid import UUID

import duckdb

from datafoundation.config import Role, Settings
from datafoundation.engine.lake_mount import _open_reserved_initial_publication_reader
from datafoundation.engine.lake_sync_append import LakeTarget
from datafoundation.engine.lake_sync_full import FullCommit
from datafoundation.engine.lake_sync_initial import InitialFullWitness
from datafoundation.engine.lake_sync_initial_verify import (
    VerifiedInitialSnapshot,
    verify_initial_snapshot,
)
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.engine.worker import await_owned_thread
from datafoundation.jobs.errors import LeaseLost
from datafoundation.jobs.registry import JobContext
from datafoundation.pipeline.sync_admission import SyncAdmissionInvalid
from datafoundation.pipeline.sync_existing_full_admission import (
    ExistingFullAdmission,
    verify_existing_full_admission,
)
from datafoundation.pipeline.sync_initial_publish import (
    _close_control,
    _single_current_inventory_observation,
)
from datafoundation.store.lake_prepare import PreparedLakeCatalog, prepare_local_lake
from datafoundation.store.lake_write_lock import RawLakeWriterKey
from datafoundation.store.lake_write_session import (
    DedicatedRawWriterLock,
    RawSyncLease,
    acquire_reserved_raw_sync_lock,
)


class ExistingPriorUnconfirmed(RuntimeError):
    def __init__(self) -> None:
        super().__init__("sync_existing_prior_unconfirmed")


@dataclass(frozen=True, repr=False)
class _ObservedExistingInitial:
    """Closed, reserved as-observed native facts, never a reusable lease."""

    admission: ExistingFullAdmission = field(repr=False)
    snapshot: VerifiedInitialSnapshot = field(repr=False)
    table_count: int
    current_file_bytes: int


# As with initial publication, preserve the actual control/prepared references
# if the native C owner did not return its genuine normal cleanup, or raw
# control closure remains unknown. Never release a possibly live owner.
_QUARANTINED_PRIOR_READS: list[tuple[DedicatedRawWriterLock, PreparedLakeCatalog | None]] = []


def _observe_prior(
    con: duckdb.DuckDBPyConnection, admitted: ExistingFullAdmission
) -> _ObservedExistingInitial:
    """Fixed actual read-only verification, based on independently read history."""
    if type(admitted) is not ExistingFullAdmission:
        raise ExistingPriorUnconfirmed()
    history = admitted.history
    definition = replace(admitted.definition, tenant_id=UUID(str(admitted.tenant)))
    if definition.digest() != admitted.definition.digest():
        raise ExistingPriorUnconfirmed()
    target = LakeTarget(
        UUID(str(admitted.tenant)),
        UUID(str(history.target_id)),
        definition.target_name,
        history.native_schema_id,
        history.native_table_id,
        UUID(str(history.native_table_uuid)),
    )
    # This reconstructs an expected creation signature from the actual
    # immutable receipt, not an original in-process native witness/carrier.
    expected = InitialFullWitness(
        target,
        history.snapshot_id,
        FullCommit(
            UUID(str(history.run_id)),
            target.dataset_id,
            definition.digest(),
            0,
            history.row_count,
        ),
    )
    sync_id = UUID(str(admitted.sync_id))
    observed = verify_initial_snapshot(con, expected, definition, sync_id=sync_id)
    if (
        observed.snapshot_time != history.snapshot_time
        or observed.rows != history.row_count
        or observed.file_count != history.file_count
        or observed.file_bytes != history.file_bytes
    ):
        raise ExistingPriorUnconfirmed()
    # The actual existing first creation cannot have an ordinary succeeding
    # replacement signature. The old full primitive remains unchanged.
    if (
        con.execute(
            "SELECT 1 FROM ducklake_snapshots('lake') WHERE commit_message=? LIMIT 1",
            [f"sync:{sync_id}"],
        ).fetchone()
        is not None
    ):
        raise ExistingPriorUnconfirmed()
    rows = con.execute(
        """SELECT schema_id,table_id,table_uuid,file_size_bytes,delete_file_size_bytes
           FROM ducklake_table_info('lake') LIMIT 2"""
    ).fetchall()
    latest = con.execute("SELECT max(snapshot_id) FROM ducklake_snapshots('lake')").fetchone()
    # Actual whole current table inventory, not a historical disk estimate.
    # The same strict true one-table helper as initial reserved publication.
    whole = _single_current_inventory_observation(observed, rows, latest)
    if whole.tables != 1 or whole.bytes_used != history.file_bytes:
        raise ExistingPriorUnconfirmed()
    return _ObservedExistingInitial(admitted, whole.snapshot, whole.tables, whole.bytes_used)


async def _fresh(ctx: JobContext, settings: Settings, admitted: ExistingFullAdmission) -> None:
    async with asyncio.timeout(3):
        await verify_existing_full_admission(ctx, settings, admitted)


async def observe_reserved_existing_initial(
    ctx: JobContext,
    settings: Settings,
    worker: WorkerSnapshotSettings,
    admitted: ExistingFullAdmission,
) -> _ObservedExistingInitial:
    """Observe/close the actual new-lease prior read; no start or DML.

    The guard is released before return. Any subsequent caller would have to
    reacquire and reattest the real native pin under its own fresh authority.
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
        or admitted.history.run_id == admitted.run_id
        or admitted.history.job_id == admitted.job_id
    ):
        raise ExistingPriorUnconfirmed()
    try:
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
    observation: _ObservedExistingInitial | None = None
    failure: BaseException | None = None
    try:
        await lock.assert_current()
        await _fresh(ctx, settings, admitted)
        prepared = await prepare_local_lake(
            ctx.db, settings, admitted.tenant, intent="open", reserved_native_test=True
        )
        await _fresh(ctx, settings, admitted)
        await lock.assert_current()
        entered = True
        async with _open_reserved_initial_publication_reader(spec, prepared) as connection:
            try:
                # The owned native thread joins before the C close even if
                # cancellation/timeout arrives. No replacement owner/refund
                # while a native read is still running.
                async with asyncio.timeout(30):
                    observation = await await_owned_thread(_observe_prior, connection, admitted)
            except Exception:
                # A normal C exit is still required to prove physical close
                # after a wrong pin, history or failed bounded observation.
                observation = None
        reader_closed = True
        if observation is None:
            raise ExistingPriorUnconfirmed()
        await _fresh(ctx, settings, admitted)
        await lock.assert_current()
    except BaseException as exc:
        failure = exc

    cleanup_cancelled = False
    if entered and not reader_closed:
        _QUARANTINED_PRIOR_READS.append((lock, prepared))
    else:
        try:
            cleanup_cancelled = await _close_control(lock, prepared, entered=entered)
        except BaseException as exc:
            if not lock._closed:
                _QUARANTINED_PRIOR_READS.append((lock, prepared))
            if isinstance(exc, asyncio.CancelledError):
                cleanup_cancelled = True
            if failure is None:
                failure = exc
    if isinstance(failure, asyncio.CancelledError) or cleanup_cancelled:
        raise asyncio.CancelledError()
    if isinstance(failure, (LeaseLost, SyncAdmissionInvalid)):
        raise failure
    if failure is not None or observation is None:
        raise ExistingPriorUnconfirmed() from None
    # Check authority again after genuine raw control closure. This does NOT
    # extend the closed native observation into a global current-pin claim.
    await _fresh(ctx, settings, admitted)
    return observation
