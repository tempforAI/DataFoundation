"""Reserved raw writer plan binding only; no lock/native execution or publication.

The future actual coordinator must re-run source/job admission and confirm
durable journal state in short transactions. Type shape alone never proves
authorization, complete input or a committed durable attempt.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

from datafoundation.config import Role, Settings
from datafoundation.engine.factory import SnapshotSpec
from datafoundation.jobs.registry import JobContext
from datafoundation.pipeline.sync_admission import SyncAdmissionInvalid
from datafoundation.pipeline.sync_initial_attempt import StartedInitialSync
from datafoundation.pipeline.sync_reader import CompleteSyncInput
from datafoundation.store.lake_write_lock import RawLakeWriterKey
from datafoundation.store.lake_write_session import RawSyncLease


@dataclass(frozen=True, repr=False)
class RawInitialWriterPlan:
    """Trusted complete-source candidate, prior to lock and durable start."""

    key: RawLakeWriterKey
    lease: RawSyncLease
    spec: SnapshotSpec = field(repr=False)
    source: CompleteSyncInput = field(repr=False)


@dataclass(frozen=True, repr=False)
class StartedRawInitialWriter:
    """Identity binding after actual committed 0021 start, not its producer."""

    plan: RawInitialWriterPlan = field(repr=False)
    started: StartedInitialSync = field(repr=False)


def build_raw_initial_writer_plan(
    ctx: JobContext, settings: Settings, spec: SnapshotSpec, source: CompleteSyncInput
) -> RawInitialWriterPlan:
    """Only derive exact job/target identity; caller must perform real admission."""

    if (
        type(ctx) is not JobContext
        or settings.role is not Role.WORKER
        or settings.tier != 2
        or settings.deploy_mode != "single"
        or type(spec) is not SnapshotSpec
        or spec.role != "worker"
        or spec.tenant_id != ctx.job.tenant_id
        or spec.job_id != ctx.job.id
        or spec.data_dir != Path(settings.data_dir)
        or set(spec.preload) != {"postgres", "ducklake"}
        or len(spec.preload) != 2
        or type(source) is not CompleteSyncInput
        or ctx.job.kind != "sync_run"
    ):
        raise SyncAdmissionInvalid()
    ctx.ensure_lease()
    admitted = source.admission
    if (
        admitted.tenant != ctx.job.tenant_id
        or admitted.sync_id != ctx.job.target_id
        or admitted.job_id != ctx.job.id
        or admitted.job_attempt != ctx.job.attempts
        or ctx.job.payload != {"run_id": str(admitted.run_id)}
        or admitted.definition.tenant_id != admitted.tenant
        or admitted.definition.mode != "full"
        or admitted.definition.primary_key
        or admitted.target_dataset_id is not None
        or type(source.rows) is not tuple
        or len(source.rows) > min(10_000, admitted.plan.max_rows)
        or len(source.rows) * len(admitted.names) > 100_000
        or type(source.retained_bytes) is not int
        or not 0 <= source.retained_bytes <= 8 * 1024 * 1024
        or bool(source.rows) != bool(source.retained_bytes)
    ):
        raise SyncAdmissionInvalid()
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
    return RawInitialWriterPlan(key, lease, spec, source)


def bind_committed_initial_start(
    plan: RawInitialWriterPlan, started: StartedInitialSync
) -> StartedRawInitialWriter:
    """Bind exact identity after the caller's actual journal commit/recheck."""

    if (
        type(plan) is not RawInitialWriterPlan
        or type(started) is not StartedInitialSync
        or started.admission != plan.source.admission
        or started.admission.tenant != plan.key.tenant_id
        or started.admission.definition.target_name != plan.key.table
        or not isinstance(started.id, UUID)
        or started.id.int == 0
        or not isinstance(started.target_dataset_id, UUID)
        or started.target_dataset_id.int == 0
        or started.target_dataset_id == started.admission.definition.source_id
        or started.input_rows != len(plan.source.rows)
        or started.retained_bytes != plan.source.retained_bytes
        or plan.lease.lease_lost.is_set()
    ):
        raise SyncAdmissionInvalid("sync_initial_started_unverified")
    return StartedRawInitialWriter(plan, started)
