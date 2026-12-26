"""Reserved first full-run durable start, before any native lake write.

No registration, lake activation, native operation, result publication or
queue terminal. No metadata transaction crosses source/native I/O. The
record prevents replay even when a later commit or cleanup is uncertain.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from uuid import UUID, uuid4

from datafoundation.config import Role, Settings
from datafoundation.jobs.registry import JobContext
from datafoundation.pipeline.sync_admission import (
    SyncAdmission,
    SyncAdmissionInvalid,
    _prepare_initial_sync_read_tx,
)
from datafoundation.pipeline.sync_reader import CompleteSyncInput


@dataclass(frozen=True)
class StartedInitialSync:
    id: UUID
    target_dataset_id: UUID
    admission: SyncAdmission = field(repr=False)
    input_rows: int
    retained_bytes: int


async def record_initial_full_start(
    ctx: JobContext, settings: Settings, source: CompleteSyncInput
) -> StartedInitialSync:
    """Commit one started intent, using actual current leased metadata.

    Called strictly before native creation, only from a reserved trusted
    orchestration component. A repeat (including a reclaimed queue attempt)
    is not authorized to run: the native outcome has to be proven separately.
    """
    if (
        type(ctx) is not JobContext
        or settings.role is not Role.WORKER
        or settings.tier != 2
        or ctx.job.kind != "sync_run"
        or type(source) is not CompleteSyncInput
        or type(source.admission) is not SyncAdmission
        or source.admission.definition.mode != "full"
        or bool(source.admission.definition.primary_key)
        or source.admission.target_dataset_id is not None
        or ctx.job.id != source.admission.job_id
        or ctx.job.tenant_id != source.admission.tenant
        or ctx.job.target_id != source.admission.sync_id
        or ctx.job.attempts != source.admission.job_attempt
        or type(source.rows) is not tuple
        or len(source.rows) > min(10_000, source.admission.plan.max_rows)
        or len(source.rows) * len(source.admission.names) > 100_000
        or type(source.retained_bytes) is not int
        or not 0 <= source.retained_bytes <= 8 * 1024 * 1024
        or bool(source.rows) != bool(source.retained_bytes)
    ):
        raise SyncAdmissionInvalid()
    ctx.ensure_lease()
    before = source.admission
    async with ctx.tenant() as tx:
        # Serialize with existing tenant changes; do not hold this transaction
        # during a remote read or actual DuckLake operation.
        if (
            await tx.fetchval("SELECT id FROM df.tenants WHERE id=$1 FOR UPDATE", before.tenant)
            != before.tenant
        ):
            raise SyncAdmissionInvalid("permission_denied")
        fresh = await _prepare_initial_sync_read_tx(
            ctx, settings, tx, before.run_id, before.tenant, before.sync_id
        )
        if fresh != before or fresh.target_dataset_id is not None:
            raise SyncAdmissionInvalid("sync_source_changed")
        if (
            await tx.fetchval(
                "SELECT 1 FROM df.datasets WHERE tenant_id=$1 AND space='raw' AND name=$2",
                before.tenant,
                before.definition.target_name,
            )
            is not None
        ):
            raise SyncAdmissionInvalid("sync_target_exists")
        attempt_id, target_id = uuid4(), uuid4()
        inserted = await tx.fetchval(
            """INSERT INTO df.sync_initial_attempts
                 (id,tenant_id,sync_id,run_id,job_id,job_attempt,owner_id,
                  source_dataset_id,target_dataset_id,target_name,sync_updated_at,
                  dataset_updated_at,definition_sha256,source_generation_sha256,
                  source_config_version,policy_version,org_authz_version,
                  epoch_generation,epoch_active,input_rows,retained_bytes)
               VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21)
               ON CONFLICT DO NOTHING RETURNING id""",
            attempt_id,
            before.tenant,
            before.sync_id,
            before.run_id,
            before.job_id,
            before.job_attempt,
            before.definition.owner_id,
            before.definition.source_id,
            target_id,
            before.definition.target_name,
            before.sync_updated_at,
            before.dataset_updated_at,
            before.definition.digest(),
            before.definition.source_generation,
            before.binding.version,
            before.owner.policy_version,
            before.owner.authz_version,
            before.credential_epoch.generation,
            before.credential_epoch.active,
            len(source.rows),
            source.retained_bytes,
        )
        if inserted != attempt_id:
            raise SyncAdmissionInvalid("sync_initial_started")
        ctx.ensure_lease()
    return StartedInitialSync(
        attempt_id, target_id, before, len(source.rows), source.retained_bytes
    )
