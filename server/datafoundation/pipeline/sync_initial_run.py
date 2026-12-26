"""Reserved joint first full source→start journal→native operation.

The component is deliberately not registered. The actual source reader must
have proved complete bounded input and released its source/native capacity.
The durable metadata start is recorded once before opening the synthetic
reserved lake. A native result is not a published dataset or completed job.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from uuid import UUID

from datafoundation.config import Role, Settings
from datafoundation.engine.factory import SnapshotSpec
from datafoundation.engine.lake_mount import open_reserved_local_lake
from datafoundation.engine.lake_sync_initial import InitialFullWitness, create_initial_full
from datafoundation.engine.worker import await_owned_thread
from datafoundation.jobs.registry import JobContext
from datafoundation.pipeline.sync_admission import SyncAdmissionInvalid, verify_initial_sync_read
from datafoundation.pipeline.sync_initial_attempt import (
    StartedInitialSync,
    record_initial_full_start,
)
from datafoundation.pipeline.sync_reader import CompleteSyncInput
from datafoundation.store.lake_prepare import prepare_local_lake


@dataclass(frozen=True)
class ReservedInitialNativeResult:
    started: StartedInitialSync = field(repr=False)
    witness: InitialFullWitness


async def _check_started(ctx: JobContext, start: StartedInitialSync) -> None:
    before = start.admission
    ctx.ensure_lease()
    async with ctx.tenant() as tx:
        row = await tx.fetchrow(
            """SELECT target_dataset_id,sync_id,run_id,job_id,job_attempt,
                      definition_sha256,source_generation_sha256,input_rows,retained_bytes
               FROM df.sync_initial_attempts WHERE tenant_id=$1 AND id=$2""",
            before.tenant,
            start.id,
        )
        if row is None or tuple(row.values()) != (
            start.target_dataset_id,
            before.sync_id,
            before.run_id,
            before.job_id,
            before.job_attempt,
            before.definition.digest(),
            before.definition.source_generation,
            start.input_rows,
            start.retained_bytes,
        ):
            raise SyncAdmissionInvalid("sync_initial_started_unverified")
    ctx.ensure_lease()


async def run_reserved_initial_full(
    ctx: JobContext, settings: Settings, spec: SnapshotSpec, source: CompleteSyncInput
) -> ReservedInitialNativeResult:
    """Synthetic-only native orchestration; no registry or activation capability.

    A repeat fails at the append-only start. Native cleanup and final metadata
    attestation must succeed before returning the internal witness, which is
    still not publication. An uncertain/orphaned native table is never deleted,
    adopted or retried by this function.
    """
    if (
        type(ctx) is not JobContext
        or settings.role is not Role.WORKER
        or settings.tier != 2
        or type(spec) is not SnapshotSpec
        or spec.role != "worker"
        or spec.tenant_id != ctx.job.tenant_id
        or spec.job_id != ctx.job.id
        or spec.data_dir != Path(settings.data_dir)
        or not {"postgres", "ducklake"} <= set(spec.preload)
        or type(source) is not CompleteSyncInput
    ):
        raise SyncAdmissionInvalid()
    # UUID values have already been validated by actual queue and source
    # admission. Normalize DB-driver UUID subclasses once for native identity.
    before = source.admission
    definition = replace(before.definition, tenant_id=UUID(str(before.tenant)))
    if definition.digest() != before.definition.digest():
        raise SyncAdmissionInvalid()
    start = await record_initial_full_start(ctx, settings, source)
    await _check_started(ctx, start)
    await verify_initial_sync_read(ctx, settings, before)
    prepared = await prepare_local_lake(
        ctx.db, settings, before.tenant, intent="open", reserved_native_test=True
    )
    async with open_reserved_local_lake(spec, prepared) as con:
        await verify_initial_sync_read(ctx, settings, before)
        await _check_started(ctx, start)
        ctx.ensure_lease()
        witness = await await_owned_thread(
            create_initial_full,
            con,
            definition,
            source.rows,
            dataset_id=start.target_dataset_id,
            sync_id=UUID(str(before.sync_id)),
            run_id=UUID(str(before.run_id)),
            eof=True,
        )
    # A native commit may exist even if these checks now reject. Never mark
    # the metadata run successful or automatically replay an uncertain effect.
    await _check_started(ctx, start)
    await verify_initial_sync_read(ctx, settings, before)
    if (
        witness.target.dataset_id != start.target_dataset_id
        or witness.target.tenant_id != before.tenant
        or witness.target.name != before.definition.target_name
        or witness.commit.run_id != before.run_id
        or witness.commit.current_rows != start.input_rows
        or witness.commit.definition_digest != before.definition.digest()
    ):
        raise SyncAdmissionInvalid("sync_commit_unconfirmed")
    return ReservedInitialNativeResult(start, witness)
