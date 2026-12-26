"""Private reserved synthetic initial publication, never a registered handler.

Only an actual in-process owned continuation can commence this path. A new
physical raw guard covers the same table while a genuine read-only snapshot
is reattested and one metadata transaction writes the entire terminal state.
The current production activation, all-writer and rotation fences are NOT
established. This narrow first proof permits only a genuinely single-table current inventory in a
previously empty synthetic lake with unlimited byte quota. No recovery path
may take a claimed/failed continuation as permission to invoke a writer.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, field, replace
from datetime import datetime
from uuid import UUID

import duckdb

from datafoundation.audit.oplog import SYSTEM, record
from datafoundation.config import Settings
from datafoundation.connect.credentials import read_credential_epoch
from datafoundation.engine.lake_mount import _open_reserved_initial_publication_reader
from datafoundation.engine.lake_sync_initial import InitialFullWitness
from datafoundation.engine.lake_sync_initial_verify import (
    VerifiedInitialSnapshot,
    verify_initial_snapshot,
)
from datafoundation.engine.lake_writer_monitor import _join_actual
from datafoundation.engine.worker import await_owned_thread
from datafoundation.jobs import queue
from datafoundation.jobs.registry import JobContext
from datafoundation.pipeline.raw_initial_writer_plan import (
    StartedRawInitialWriter,
    bind_committed_initial_start,
    build_raw_initial_writer_plan,
)
from datafoundation.pipeline.sync_admission import _prepare_initial_sync_read_tx
from datafoundation.pipeline.sync_initial_attempt import StartedInitialSync
from datafoundation.pipeline.sync_initial_publication import (
    InitialPublicationShape,
    prepare_initial_publication_shape,
)
from datafoundation.pipeline.sync_owned_continuation import (
    _claim_owned_continuation,
    _OwnedInitialContinuation,
)
from datafoundation.pipeline.sync_owned_guard import ReservedWriterAuthority
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Tx
from datafoundation.store.lake_prepare import PreparedLakeCatalog, prepare_local_lake
from datafoundation.store.lake_write_session import (
    DedicatedRawWriterLock,
    acquire_reserved_raw_sync_lock,
)


class InitialPublicationUnconfirmed(RuntimeError):
    def __init__(self) -> None:
        # Even a transport failure during metadata COMMIT can conceal a real
        # success. No exception is authority to retry the native write.
        super().__init__("sync_initial_publication_unconfirmed")


@dataclass(frozen=True, repr=False)
class _WholeCurrentInitialInventory:
    snapshot: VerifiedInitialSnapshot = field(repr=False)
    bytes_used: int
    tables: int


@dataclass(frozen=True)
class ReservedInitialPublication:
    attempt_id: UUID
    target_id: UUID
    snapshot_id: int
    rows: int
    bytes_written: int
    publication_digest: str
    control_reconciliation_required: bool = False


# Real references are retained for uncertain C/prepared/control close. The C
# reservation owns its spill until actual physical cleanup.
# A confirmed metadata commit is still committed even if control cleanup
# cannot be proved. This is not a production recovery queue.
_QUARANTINED_PUBLICATIONS: list[tuple[DedicatedRawWriterLock, PreparedLakeCatalog | None]] = []


def _single_current_inventory_observation(
    snapshot: VerifiedInitialSnapshot, rows: object, latest: object
) -> _WholeCurrentInitialInventory:
    """Validate the whole current table_info inventory (08 §4.9), not disk/history."""
    if type(snapshot) is not VerifiedInitialSnapshot or type(rows) is not list or len(rows) != 1:
        raise InitialPublicationUnconfirmed()
    target = snapshot.witness.target
    row = rows[0]
    if (
        type(row) is not tuple
        or len(row) != 5
        or type(row[0]) is not int
        or type(row[1]) is not int
        or type(row[2]) is not UUID
        or row[:3] != (target.schema_id, target.table_id, target.table_uuid)
        or type(row[3]) is not int
        or type(row[4]) is not int
        or not 0 <= row[3] < 2**63
        or row[4] != 0
        or row[3] != snapshot.file_bytes
        or type(latest) is not tuple
        or len(latest) != 1
        or type(latest[0]) is not int
        or latest != (snapshot.witness.snapshot_id,)
    ):
        raise InitialPublicationUnconfirmed()
    return _WholeCurrentInitialInventory(snapshot, row[3] + row[4], 1)


def _observe_native(
    con: duckdb.DuckDBPyConnection, started: StartedInitialSync, witness: InitialFullWitness
) -> _WholeCurrentInitialInventory:
    definition = replace(
        started.admission.definition, tenant_id=UUID(str(started.admission.tenant))
    )
    if definition.digest() != started.admission.definition.digest():
        raise InitialPublicationUnconfirmed()
    snapshot = verify_initial_snapshot(
        con, witness, definition, sync_id=UUID(str(started.admission.sync_id))
    )
    # No table-name filter: require a complete current table_info inventory of exactly one row.
    # The original snapshot verifier has already checked the real READ_ONLY
    # mount, table identity, commit, rows and no delete files. A second row
    # or any unknown layout is unavailable; do not use a partial aggregate.
    rows = con.execute(
        """SELECT schema_id,table_id,table_uuid,file_size_bytes,delete_file_size_bytes
           FROM ducklake_table_info('lake') LIMIT 2"""
    ).fetchall()
    latest = con.execute("SELECT max(snapshot_id) FROM ducklake_snapshots('lake')").fetchone()
    return _single_current_inventory_observation(snapshot, rows, latest)


async def _journal_matches(tx: Tx, started: StartedInitialSync) -> None:
    a = started.admission
    row = await tx.fetchrow(
        """SELECT target_dataset_id,sync_id,run_id,job_id,job_attempt,
                  owner_id,source_dataset_id,target_name,sync_updated_at,dataset_updated_at,
                  definition_sha256,source_generation_sha256,source_config_version,
                  policy_version,org_authz_version,epoch_generation,epoch_active,
                  input_rows,retained_bytes
           FROM df.sync_initial_attempts WHERE tenant_id=$1 AND id=$2""",
        a.tenant,
        started.id,
    )
    if row is None or tuple(row.values()) != (
        started.target_dataset_id,
        a.sync_id,
        a.run_id,
        a.job_id,
        a.job_attempt,
        a.definition.owner_id,
        a.definition.source_id,
        a.definition.target_name,
        a.sync_updated_at,
        a.dataset_updated_at,
        a.definition.digest(),
        a.definition.source_generation,
        a.binding.version,
        a.owner.policy_version,
        a.owner.authz_version,
        a.credential_epoch.generation,
        a.credential_epoch.active,
        started.input_rows,
        started.retained_bytes,
    ):
        raise InitialPublicationUnconfirmed()


async def _stable_current_epoch(tx: Tx, settings: Settings, started: StartedInitialSync) -> None:
    epoch = await read_credential_epoch(
        tx, settings.master_key, settings.master_key_previous, for_write=True
    )
    if (
        epoch != started.admission.credential_epoch
        or epoch.phase != "stable"
        or epoch.active != 1
        or epoch.current != 1
        or epoch.previous is not None
    ):
        raise InitialPublicationUnconfirmed()


async def _fresh_metadata_shape(
    tx: Tx,
    ctx: JobContext,
    settings: Settings,
    started: StartedInitialSync,
    whole: _WholeCurrentInitialInventory,
) -> InitialPublicationShape:
    a = started.admission
    tenant = await tx.fetchrow(
        """SELECT status,lake_enabled,lake_quota_bytes,lake_table_limit,lake_bytes_used,
                  lake_table_count,policy_version,org_authz_version
           FROM df.tenants WHERE id=$1 FOR UPDATE""",
        a.tenant,
    )
    if (
        tenant is None
        or tenant["status"] != "active"
        or tenant["lake_enabled"] is not True
        or tenant["lake_quota_bytes"] is not None
        or type(tenant["lake_table_limit"]) is not int
        or tenant["lake_table_limit"] < 1
        or tenant["lake_bytes_used"] != 0
        or tenant["lake_table_count"] != 0
        or tenant["policy_version"] != a.owner.policy_version
        or tenant["org_authz_version"] != a.owner.authz_version
        or whole.tables != 1
        or whole.bytes_used != whole.snapshot.file_bytes
    ):
        raise InitialPublicationUnconfirmed()
    fresh = await _prepare_initial_sync_read_tx(ctx, settings, tx, a.run_id, a.tenant, a.sync_id)
    if fresh != a or fresh.owner.kind != "member" or fresh.owner.account_role != "owner":
        raise InitialPublicationUnconfirmed()
    if fresh.owner.user_id != fresh.definition.owner_id:
        raise InitialPublicationUnconfirmed()
    await _journal_matches(tx, started)
    await _stable_current_epoch(tx, settings, started)
    if (
        await tx.fetchval(
            """SELECT EXISTS(SELECT 1 FROM df.datasets WHERE tenant_id=$1 AND
                 (kind='lake' OR id=$2 OR (space='raw' AND name=$3)))""",
            a.tenant,
            started.target_dataset_id,
            a.definition.target_name,
        )
        is not False
    ):
        raise InitialPublicationUnconfirmed()
    # No implicit new visibility via any preexisting all/raw/new-id grant,
    # including a currently inactive/future grant. This reserved proof does
    # not try to reinterpret a broad authorization for a new resource.
    if (
        await tx.fetchval(
            """SELECT EXISTS(SELECT 1 FROM df.grants WHERE tenant_id=$1 AND
               (resource_type='all' OR (resource_type='space' AND resource_ref='raw')
                OR (resource_type='dataset' AND resource_ref=$2)))""",
            a.tenant,
            str(started.target_dataset_id),
        )
        is not False
    ):
        raise InitialPublicationUnconfirmed()
    snapshot = await load_snapshot_tx(
        tx, a.tenant, a.definition.owner_id, "web", dataset_ids=frozenset({a.definition.source_id})
    )
    if snapshot.principal != fresh.owner or len(snapshot.datasets) != 1:
        raise InitialPublicationUnconfirmed()
    shape = prepare_initial_publication_shape(started, whole.snapshot, fresh, snapshot.datasets[0])
    business = tuple(c for c in shape.columns if not c.is_system)
    rows = await tx.fetch(
        """SELECT id,name,logical_type,engine_type,semantic_type,sensitivity,mask_fn,
                  is_system,sensitivity_pending,sensitivity_auto_raised,suspected_credential,
                  deprecated,removed_at FROM df.dataset_columns
           WHERE tenant_id=$1 AND dataset_id=$2 AND id=ANY($3::uuid[]) FOR SHARE""",
        a.tenant,
        shape.source_id,
        [c.source_column_id for c in business],
    )
    per_id = {r["id"]: r for r in rows}
    if len(per_id) != len(business) or len(rows) != len(business):
        raise InitialPublicationUnconfirmed()
    for c in business:
        row = per_id.get(c.source_column_id)
        if (
            row is None
            or row["name"] != c.source_column_name
            or row["logical_type"] != c.logical_type
            or row["engine_type"] != c.engine_type
            or row["semantic_type"] != c.semantic_type
            or row["sensitivity"] != c.sensitivity
            or row["mask_fn"] is not None
            or row["removed_at"] is not None
            or any(
                row[k] is not False
                for k in (
                    "is_system",
                    "sensitivity_pending",
                    "sensitivity_auto_raised",
                    "suspected_credential",
                    "deprecated",
                )
            )
        ):
            raise InitialPublicationUnconfirmed()
    return shape


def _publication_digest(started: StartedInitialSync, shape: InitialPublicationShape) -> str:
    data = {
        "attempt_id": str(started.id),
        "tenant_id": str(shape.tenant_id),
        "target_id": str(shape.target_id),
        "source_id": str(shape.source_id),
        "sync_id": str(shape.sync_id),
        "run_id": str(shape.run_id),
        "owner_id": str(shape.owner_id),
        "name": shape.name,
        "native": [shape.native_schema_id, shape.native_table_id, str(shape.native_table_uuid)],
        "snapshot_id": shape.snapshot_id,
        "snapshot_time": shape.loaded_at.isoformat(),
        "rows": shape.row_count,
        "bytes": shape.actual_file_bytes,
        "columns": [
            [
                c.name,
                c.logical_type,
                c.engine_type,
                c.sensitivity,
                c.semantic_type,
                c.is_system,
                str(c.source_column_id) if c.source_column_id is not None else None,
                c.source_column_name,
            ]
            for c in shape.columns
        ],
    }
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


async def _publish_tx(
    tx: Tx,
    ctx: JobContext,
    settings: Settings,
    started: StartedInitialSync,
    whole: _WholeCurrentInitialInventory,
    lock: DedicatedRawWriterLock,
) -> ReservedInitialPublication:
    a = started.admission
    await tx.execute("SELECT set_config('lock_timeout','2s',true)")
    await tx.execute("SELECT set_config('statement_timeout','5s',true)")
    shape = await _fresh_metadata_shape(tx, ctx, settings, started, whole)
    await lock._assert_reserved_publication_held(tx)
    run = await tx.fetchrow(
        """SELECT started_at FROM df.sync_runs
           WHERE tenant_id=$1 AND id=$2 AND sync_id=$3 AND job_id=$4
             AND status='running' AND mode='full' AND rows_read=0 AND rows_inserted=0
             AND rows_updated=0 AND rows_soft_deleted=0 AND cast_failures=0
             AND cursor_before IS NULL AND cursor_after IS NULL AND cardinality(snapshot_ids)=0
             AND bytes_written=0 AND chunks_done=0 AND warnings='[]'::jsonb
             AND error_code='' AND error_message='' AND finished_at IS NULL FOR UPDATE""",
        a.tenant,
        a.run_id,
        a.sync_id,
        a.job_id,
    )
    finished = await tx.fetchval("SELECT clock_timestamp()")
    if (
        run is None
        or type(run["started_at"]) is not datetime
        or type(finished) is not datetime
        or not run["started_at"] <= shape.loaded_at <= finished
    ):
        raise InitialPublicationUnconfirmed()
    elapsed = finished - run["started_at"]
    duration = elapsed.days * 86400000 + elapsed.seconds * 1000 + elapsed.microseconds // 1000
    if not 0 <= duration < 2**31:
        raise InitialPublicationUnconfirmed()
    physical = json.dumps(
        {
            "native_identity": {
                "schema_id": shape.native_schema_id,
                "table_id": shape.native_table_id,
                "table_uuid": str(shape.native_table_uuid),
            }
        }
    )
    target = await tx.fetchval(
        """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,physical,
                  owner_id,row_estimate,last_loaded_at,last_snapshot_id,quality_status,created_by)
           VALUES($1,$2,'raw',$3,'lake','ducklake','sync',$4::jsonb,$5,$6,$7,$8,'unknown',$5)
           RETURNING id""",
        shape.target_id,
        shape.tenant_id,
        shape.name,
        physical,
        shape.owner_id,
        shape.row_count,
        shape.loaded_at,
        shape.snapshot_id,
    )
    if target != shape.target_id:
        raise InitialPublicationUnconfirmed()
    for ordinal, col in enumerate(shape.columns, 1):
        if (
            await tx.execute(
                """INSERT INTO df.dataset_columns(tenant_id,dataset_id,ordinal,name,logical_type,
                      engine_type,nullable,sensitivity,semantic_type,is_system,source_column)
               VALUES($1,$2,$3,$4,$5,$6,true,$7,$8,$9,$10)""",
                shape.tenant_id,
                shape.target_id,
                ordinal,
                col.name,
                col.logical_type,
                col.engine_type,
                col.sensitivity,
                col.semantic_type,
                col.is_system,
                col.source_column_name or "",
            )
            != "INSERT 0 1"
        ):
            raise InitialPublicationUnconfirmed()
        if not col.is_system:
            if (
                col.source_column_name is None
                or await tx.execute(
                    """INSERT INTO df.lineage_columns(tenant_id,to_dataset_id,to_column,
                          from_dataset_id,from_column,kind,via_type,via_id)
                   VALUES($1,$2,$3,$4,$5,'direct','sync',$6)""",
                    shape.tenant_id,
                    shape.target_id,
                    col.name,
                    shape.source_id,
                    col.source_column_name,
                    str(shape.sync_id),
                )
                != "INSERT 0 1"
            ):
                raise InitialPublicationUnconfirmed()
    if (
        await tx.execute(
            "INSERT INTO df.lineage_edges(tenant_id,from_type,from_id,to_"
            "type,to_id,via_type,via_id)\n           VALUES($1,'dataset',$"
            "2,'dataset',$3,'sync',$4)",
            shape.tenant_id,
            str(shape.source_id),
            str(shape.target_id),
            str(shape.sync_id),
        )
        != "INSERT 0 1"
    ):
        raise InitialPublicationUnconfirmed()
    if (
        await tx.fetchval(
            "UPDATE df.syncs SET target_dataset_id=$3,last_run_id=$4,last"
            "_success_at=$5,updated_at=$5\n           WHERE tenant_id=$1 A"
            "ND id=$2 AND target_dataset_id IS NULL AND last_run_id IS NU"
            "LL\n             AND last_success_at IS NULL AND cursor_value"
            " IS NULL AND enabled AND state='active'\n             AND mod"
            "e='full' AND source_dataset_id=$6 AND owner_id=$7 AND update"
            "d_at=$8\n             AND target_name=$9 RETURNING id",
            a.tenant,
            a.sync_id,
            shape.target_id,
            a.run_id,
            finished,
            shape.source_id,
            shape.owner_id,
            a.sync_updated_at,
            shape.name,
        )
        != a.sync_id
    ):
        raise InitialPublicationUnconfirmed()
    if (
        await tx.fetchval(
            """UPDATE df.sync_runs SET status='succeeded',rows_read=$4,rows_inserted=$4,
                   snapshot_ids=ARRAY[$5::bigint],bytes_written=$6,chunks_done=1,
                   finished_at=$7,duration_ms=$8
           WHERE tenant_id=$1 AND id=$2 AND job_id=$3 AND status='running'
             AND rows_read=0 AND rows_inserted=0 AND chunks_done=0 AND cardinality(snapshot_ids)=0
           RETURNING id""",
            a.tenant,
            a.run_id,
            a.job_id,
            shape.row_count,
            shape.snapshot_id,
            shape.actual_file_bytes,
            finished,
            duration,
        )
        != a.run_id
    ):
        raise InitialPublicationUnconfirmed()
    if (
        await tx.fetchval(
            """UPDATE df.tenants SET lake_bytes_used=$2,lake_table_count=1,usage_updated_at=$3,
                   policy_version=policy_version+1,updated_at=$3
           WHERE id=$1 AND policy_version=$4 AND lake_enabled AND lake_quota_bytes IS NULL
             AND lake_bytes_used=0 AND lake_table_count=0 RETURNING id""",
            shape.tenant_id,
            whole.bytes_used,
            finished,
            a.owner.policy_version,
        )
        != shape.tenant_id
    ):
        raise InitialPublicationUnconfirmed()
    digest = _publication_digest(started, shape)
    result = {
        "initial_attempt_id": str(started.id),
        "target_dataset_id": str(shape.target_id),
        "run_id": str(a.run_id),
        "snapshot_id": shape.snapshot_id,
        "rows": shape.row_count,
        "bytes_written": shape.actual_file_bytes,
        "publication_digest": digest,
    }
    audit_id = await record(
        tx,
        tenant_id=shape.tenant_id,
        actor=SYSTEM,
        action="sync.initial_publish",
        target_type="dataset",
        target_id=str(shape.target_id),
        target_name=f"raw.{shape.name}",
        detail=result,
    )
    # A late verified epoch mismatch or actual lease expiry rolls back EVERY
    # row above. No external connection is touched inside this transaction.
    await _stable_current_epoch(tx, settings, started)
    await lock._assert_reserved_publication_held(tx)
    ctx.ensure_lease()
    if not await queue.finish(tx, ctx.job, "done", result=result):
        raise InitialPublicationUnconfirmed()
    # The receipt trigger validates actual same-transaction metadata/job/audit
    # row versions and derives bounded terminal metadata. It is not a native
    # or current-read authorization. A failed INSERT rolls back every row.
    receipt = await tx.fetchval(
        """INSERT INTO df.sync_initial_publication_receipts(
                  tenant_id,attempt_id,audit_id,native_schema_id,native_table_id,
                  native_table_uuid,snapshot_id,snapshot_time,row_count,file_count,
                  file_bytes,publication_digest)
           VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12) RETURNING attempt_id""",
        shape.tenant_id,
        started.id,
        audit_id,
        shape.native_schema_id,
        shape.native_table_id,
        shape.native_table_uuid,
        shape.snapshot_id,
        shape.loaded_at,
        shape.row_count,
        whole.snapshot.file_count,
        shape.actual_file_bytes,
        digest,
    )
    if receipt != started.id:
        raise InitialPublicationUnconfirmed()
    return ReservedInitialPublication(
        started.id,
        shape.target_id,
        shape.snapshot_id,
        shape.row_count,
        shape.actual_file_bytes,
        digest,
    )


async def _check_authority(authority: ReservedWriterAuthority) -> None:
    async with asyncio.timeout(3):
        await authority.verify()


async def _close_control(
    lock: DedicatedRawWriterLock, prepared: PreparedLakeCatalog | None, *, entered: bool
) -> bool:
    async def clean() -> None:
        if prepared is not None and not entered:
            await prepared.aclose(native_closed=True)
        # This reacquired guard has never been bound to a native writer. Its
        # read-only C operation is actually closed before we reach here.
        await lock.close_unused()

    task = asyncio.create_task(clean())
    cancelled = await _join_actual(task)
    task.result()
    return cancelled


async def publish_reserved_owned_initial(
    ctx: JobContext, settings: Settings, continuation: _OwnedInitialContinuation
) -> ReservedInitialPublication:
    """Consume once, hold a new real raw guard, prove and persist atomically.

    Only for the independent synthetic lifecycle. The Registry executor must
    NOT call this handler: it would otherwise try to finish the job twice.
    A future ambiguous metadata outcome requires a new read-only reconciliation
    of actual durable journal/target/columns/lineage/run/job/audit and native
    identity, not this function again. No user-visible authority is registered.
    """
    try:
        bound, witness = _claim_owned_continuation(continuation)  # before first await
        plan, started = bound.plan, bound.started
        if (
            type(bound) is not StartedRawInitialWriter
            or plan.lease.lease_lost is not ctx.lease_lost
            or build_raw_initial_writer_plan(ctx, settings, plan.spec, plan.source) != plan
            or bind_committed_initial_start(plan, started) != bound
        ):
            raise InitialPublicationUnconfirmed()
        authority = ReservedWriterAuthority(ctx, settings, started)
        await _check_authority(authority)
        lock = await acquire_reserved_raw_sync_lock(ctx.db, settings, plan.key, plan.lease)
    except asyncio.CancelledError:
        raise
    except Exception:
        raise InitialPublicationUnconfirmed() from None

    prepared: PreparedLakeCatalog | None = None
    entered = False
    reader_closed = False
    result: ReservedInitialPublication | None = None
    failure: BaseException | None = None
    try:
        await lock.assert_current()
        await _check_authority(authority)
        prepared = await prepare_local_lake(
            ctx.db, settings, started.admission.tenant, intent="open", reserved_native_test=True
        )
        await _check_authority(authority)
        entered = True
        observation: _WholeCurrentInitialInventory | None = None
        async with _open_reserved_initial_publication_reader(plan.spec, prepared) as connection:
            try:
                observation = await await_owned_thread(
                    _observe_native, connection, started, witness
                )
            except Exception:
                # An invalid native observation is not success; permit the
                # actual read-only mount's normal physical close first.
                observation = None
        reader_closed = True
        if observation is None:
            raise InitialPublicationUnconfirmed()
        await _check_authority(authority)
        await lock.assert_current()
        # No guard query (it would take a second tenant transaction), source
        # remote read, native call, or externally visible effect inside.
        async with asyncio.timeout(8):
            async with ctx.tenant() as tx:
                committed = await _publish_tx(tx, ctx, settings, started, observation, lock)
        # Only a returned metadata transaction is a confirmed commit; loss
        # of the commit response never mints this result or permits a retry.
        result = committed
    except BaseException as exc:
        failure = exc

    cleanup_cancelled = False
    if entered and not reader_closed:
        _QUARANTINED_PUBLICATIONS.append((lock, prepared))
    else:
        try:
            cleanup_cancelled = await _close_control(lock, prepared, entered=entered)
        except BaseException as exc:
            if not lock._closed:
                _QUARANTINED_PUBLICATIONS.append((lock, prepared))
            if result is not None:
                # Known database success is not rewritten as failure on a
                # late control cleanup error. The operational issue is kept.
                result = replace(result, control_reconciliation_required=True)
            if isinstance(exc, asyncio.CancelledError):
                cleanup_cancelled = True
    if isinstance(failure, asyncio.CancelledError) or cleanup_cancelled:
        # The job's known durable success, if any, is not rolled back by
        # caller cancellation. No native re-invocation is allowed.
        raise asyncio.CancelledError()
    if result is None or failure is not None:
        raise InitialPublicationUnconfirmed() from None
    return result
