"""Actual fresh reserved writer authority; never a native commit grant.

The metadata check is short and must not span native I/O. The immutable
initial journal, current job/owner/source, and actual writer epoch all have
to match. This does not fence the independent DuckLake COMMIT atomically.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from datafoundation.config import Settings
from datafoundation.jobs.registry import JobContext
from datafoundation.pipeline.sync_admission import SyncAdmissionInvalid
from datafoundation.pipeline.sync_initial_attempt import StartedInitialSync
from datafoundation.pipeline.sync_writer_epoch import verify_reserved_initial_writer_epoch


@dataclass(frozen=True, repr=False)
class ReservedWriterAuthority:
    ctx: JobContext = field(repr=False)
    settings: Settings = field(repr=False)
    started: StartedInitialSync = field(repr=False)

    async def verify(self) -> None:
        if type(self.ctx) is not JobContext or type(self.started) is not StartedInitialSync:
            raise SyncAdmissionInvalid("sync_initial_started_unverified")
        start = self.started
        original = start.admission
        await verify_reserved_initial_writer_epoch(self.ctx, self.settings, original)
        self.ctx.ensure_lease()
        async with self.ctx.tenant() as tx:
            row = await tx.fetchrow(
                """SELECT target_dataset_id,sync_id,run_id,job_id,job_attempt,
                          owner_id,source_dataset_id,target_name,sync_updated_at,dataset_updated_at,
                          definition_sha256,source_generation_sha256,source_config_version,
                          policy_version,org_authz_version,epoch_generation,epoch_active,
                          input_rows,retained_bytes
                   FROM df.sync_initial_attempts WHERE tenant_id=$1 AND id=$2""",
                original.tenant,
                start.id,
            )
            if row is None or tuple(row.values()) != (
                start.target_dataset_id,
                original.sync_id,
                original.run_id,
                original.job_id,
                original.job_attempt,
                original.definition.owner_id,
                original.definition.source_id,
                original.definition.target_name,
                original.sync_updated_at,
                original.dataset_updated_at,
                original.definition.digest(),
                original.definition.source_generation,
                original.binding.version,
                original.owner.policy_version,
                original.owner.authz_version,
                original.credential_epoch.generation,
                original.credential_epoch.active,
                start.input_rows,
                start.retained_bytes,
            ):
                raise SyncAdmissionInvalid("sync_initial_started_unverified")
        self.ctx.ensure_lease()
