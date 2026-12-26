"""Reserved synthetic read-only quality execution and atomic result terminal.

Explicitly not installed in product worker registry/API or downstream scheduler.
A real complete pinned aggregate, successful native close/attestations and the
same still-current leased metadata binding must all precede any counted result.
"""

from __future__ import annotations

from uuid import UUID

from datafoundation.config import Role, Settings
from datafoundation.engine.factory import EngineCleanupFailed, EngineUnavailable, SnapshotSpec
from datafoundation.engine.lake_mount import open_reserved_readonly_worker_lake
from datafoundation.engine.lake_quality import NativeQualityResult, read_reserved_quality
from datafoundation.jobs import queue
from datafoundation.pipeline.quality_binding import (
    PreparedQuality,
    _prepare,
    prepare_quality,
    record_unavailable,
)
from datafoundation.pipeline.quality_result import QualityInvalid
from datafoundation.store import Database
from datafoundation.store.lake_prepare import LakePreparationError, prepare_local_lake


async def _persist_counted(
    db: Database, job: queue.Job, before: PreparedQuality, evidence: NativeQualityResult
) -> UUID:
    """Private terminal writer, called only after native reservation has closed."""
    async with db.in_tenant(job.tenant_id) as tx:
        current = await _prepare(tx, job)
        b = current.binding
        result = evidence.result
        if (
            current != before
            or current.native is None
            or evidence.binding_digest != b.digest
            or evidence.snapshot_id != b.snapshot_id
            or result.status not in {"pass", "fail"}
            or result.violations is None
            or result.total is None
            or result.error_code
        ):
            raise QualityInvalid()
        result_id: UUID = await tx.fetchval(
            """INSERT INTO df.quality_results(
                 tenant_id,rule_id,dataset_id,snapshot_id,status,violations,total,ratio,
                 duration_ms,job_id,started_at,finished_at,binding_version,rule_updated_at,
                 dataset_updated_at,policy_version,org_authz_version,job_attempt,
                 binding_sha256,bound_dataset_id,source_identity_sha256)
               VALUES($1,$2,$3,$4,$5,$6,$7,$8,
                      least(2147483647, greatest(0,
                          extract(epoch FROM clock_timestamp()-$9)*1000))::int,
                      $10,$9,clock_timestamp(),1,$11,$12,$13,$14,$15,$16,$3,$17)
               RETURNING id""",
            b.tenant_id,
            b.rule_id,
            b.dataset_id,
            b.snapshot_id,
            result.status,
            result.violations,
            result.total,
            result.ratio,
            b.started_at,
            b.job_id,
            b.rule_updated_at,
            b.dataset_updated_at,
            b.policy_version,
            b.org_authz_version,
            b.job_attempt,
            b.digest,
            evidence.source_digest,
        )
        # The check ran successfully even if data was not conforming. The
        # persisted quality result conveys fail; executor completion is done.
        # Final lease CAS failure rolls back the result instead of retrying it.
        if not await queue.finish(tx, job, "done", result={"quality_result_id": str(result_id)}):
            raise QualityInvalid()
        # Reserved component only. Never set quality_status from one rule or
        # release any dependency. Future downstream gate must verify all rules
        # and the actual current source identity and snapshot again.
        return result_id


async def run_reserved_quality(
    db: Database, settings: Settings, spec: SnapshotSpec, job: queue.Job
) -> UUID:
    """Synthetic-only reserved execution; no implicit registry or customer data."""
    if (
        type(spec) is not SnapshotSpec
        or settings.role is not Role.WORKER
        or spec.role != "worker"
        or spec.tenant_id != job.tenant_id
        or spec.job_id != job.id
    ):
        raise QualityInvalid()
    before = await prepare_quality(db, job)
    if before.native is None:
        return await record_unavailable(db, job, before)
    try:
        prepared = await prepare_local_lake(
            db, settings, job.tenant_id, intent="open", reserved_native_test=True
        )
        async with open_reserved_readonly_worker_lake(spec, prepared) as con:
            evidence = await read_reserved_quality(con, before)
    except EngineCleanupFailed:
        # Quarantined native capacity cannot be released/converted to a
        # successful terminal. Leave real recovery to the lease owner.
        raise
    except (EngineUnavailable, LakePreparationError, QualityInvalid):
        return await record_unavailable(db, job, before)
    # The context completed all actual native/peer/path postattestations and
    # close. Start a fresh metadata transaction to reauthorize the result.
    return await _persist_counted(db, job, before, evidence)
