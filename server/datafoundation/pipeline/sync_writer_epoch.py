"""Reserved writer epoch guard, not a native or publication authorization.

The current lake credential reader only understands actual epoch 1. A
previous-only source reader, legacy-unverified state, prepared rotation or
new active epoch must not start an owned native initial writer. This short
metadata transaction is not a lock across native execution. Future owning
orchestration must repeat it before the durable start/native and after close.
"""

from __future__ import annotations

from uuid import UUID

from datafoundation.config import Role, Settings
from datafoundation.connect.credentials import read_credential_epoch
from datafoundation.jobs.registry import JobContext
from datafoundation.pipeline.sync_admission import (
    SyncAdmission,
    SyncAdmissionInvalid,
    _prepare_initial_sync_read_tx,
    _run_id,
)
from datafoundation.store.sealing import DecryptError


async def verify_reserved_initial_writer_epoch(
    ctx: JobContext, settings: Settings, original: SyncAdmission
) -> None:
    """Check actual current source/job and an independently verified write epoch."""
    if (
        type(ctx) is not JobContext
        or settings.role is not Role.WORKER
        or settings.tier != 2
        or settings.deploy_mode != "single"
        or type(original) is not SyncAdmission
        or ctx.job.kind != "sync_run"
        or not isinstance(ctx.job.target_id, UUID)
        or original.tenant != ctx.job.tenant_id
        or original.sync_id != ctx.job.target_id
        or original.job_id != ctx.job.id
        or original.job_attempt != ctx.job.attempts
        or original.definition.mode != "full"
        or original.target_dataset_id is not None
    ):
        raise SyncAdmissionInvalid("sync_writer_epoch_unavailable")
    ctx.ensure_lease()
    run_id = _run_id(ctx)
    if original.run_id != run_id:
        raise SyncAdmissionInvalid("sync_writer_epoch_unavailable")
    async with ctx.tenant() as tx:
        fresh = await _prepare_initial_sync_read_tx(
            ctx, settings, tx, run_id, original.tenant, original.sync_id
        )
        if fresh != original:
            raise SyncAdmissionInvalid("sync_source_changed")
        try:
            actual = await read_credential_epoch(
                tx, settings.master_key, settings.master_key_previous, for_write=True
            )
        except DecryptError:
            raise SyncAdmissionInvalid("sync_writer_epoch_unavailable") from None
        # No silent use of a legacy canary as a release/rotation witness.
        # Epoch 2+ lakes and an active rotation are intentionally unavailable.
        if (
            actual != fresh.credential_epoch
            or actual.phase != "stable"
            or actual.active != 1
            or actual.current != 1
            or actual.previous is not None
        ):
            raise SyncAdmissionInvalid("sync_writer_epoch_unavailable")
        ctx.ensure_lease()
    ctx.ensure_lease()
