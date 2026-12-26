"""Durable synthetic-testable master-sync run/checkpoint/state writes under tenant RLS."""

from __future__ import annotations

import json
from dataclasses import dataclass
from uuid import UUID

from datafoundation.config import Secret
from datafoundation.connect.credentials import credential_ring
from datafoundation.connect.master_sync.execution import ItemOutcome
from datafoundation.connect.master_sync.mapping import (
    MappingError,
    ValidatedMapping,
    canonical_json,
    mapping_document,
)
from datafoundation.connect.master_sync.material import load_material, open_identity, seal_identity
from datafoundation.connect.master_sync.planner import KnownState, PreparedRow, RunPlan
from datafoundation.jobs.errors import LeaseLost
from datafoundation.store import Database, Tx
from datafoundation.store.db import Row
from datafoundation.store.key_epoch_db import DbKeyring
from datafoundation.store.sealing import DecryptError


@dataclass(frozen=True)
class LeaseProof:
    locked_by: str
    attempts: int


async def _identity_ring(tx: Tx, master_key: Secret, previous: Secret | None) -> DbKeyring:
    # Identity material only prepares a future confirmed mark operation.
    # A standby key must not prepare/use it as an authority. The actual
    # envelope INSERT/UPDATE below is fenced by the 0018 trigger.
    try:
        return await credential_ring(tx, master_key, previous, for_write=True)
    except DecryptError:
        raise MappingError("identity_material_unavailable") from None


async def _lease_in_tx(tx: Tx, job_id: UUID, lease: LeaseProof | None) -> None:
    # Component fixtures can exercise persistence independent of queue. Actual
    # MasterSyncCoordinator always supplies the claimed JobContext proof.
    if lease is not None:
        found = await tx.fetchval(
            """SELECT id FROM df.df_jobs WHERE id=$1 AND status='running'
               AND locked_by=$2 AND attempts=$3 AND locked_until>=clock_timestamp() FOR SHARE""",
            job_id,
            lease.locked_by,
            lease.attempts,
        )
        if found != job_id:
            raise LeaseLost(str(job_id))


async def load_known(
    db: Database, tenant: UUID, mapping_id: UUID, *, limit: int = 1_000_000
) -> dict[bytes, KnownState]:
    if type(limit) is not int or not 1 <= limit <= 1_000_000:
        raise MappingError("source_too_large")
    async with db.in_tenant(tenant) as tx:
        rows = await tx.fetch(
            """SELECT identity_digest,payload_digest,marked_deleted FROM df.master_sync_state
               WHERE master_sync_id=$1 LIMIT $2""",
            mapping_id,
            limit + 1,
        )
    if len(rows) > limit:
        raise MappingError("source_too_large")
    return {
        bytes(row["identity_digest"]): KnownState(
            bytes(row["payload_digest"]), bool(row["marked_deleted"])
        )
        for row in rows
    }


async def _run_row(tx: Tx, mapping: ValidatedMapping, run_id: UUID, job_id: UUID) -> Row:
    spec = mapping.spec
    row = await tx.fetchrow(
        """SELECT r.*,s.enabled,s.owner_id,s.source_dataset_id,s.object_type,
                      s.identity,s.fields,s.filter,s.delete_policy,s.batch_size
              FROM df.master_sync_runs r JOIN df.master_syncs s
                ON s.tenant_id=r.tenant_id AND s.id=r.master_sync_id
             WHERE r.id=$1 AND r.master_sync_id=$2 AND r.job_id=$3
               AND r.tenant_id=$4 FOR UPDATE OF r""",
        run_id,
        spec.id,
        job_id,
        spec.tenant_id,
    )
    if (
        row is None
        or row["status"] != "running"
        or not row["enabled"]
        or row["owner_id"] != spec.owner_id
        or row["source_dataset_id"] != spec.source_dataset_id
        or row["object_type"] != spec.object_type
    ):
        raise MappingError("run_unavailable")
    expected = mapping_document(spec)
    for key, value in expected.items():
        current = row[key]
        if key in {"identity", "fields", "delete_policy"} and isinstance(current, str):
            current = json.loads(current)
        if canonical_json(current) != canonical_json(value):
            raise MappingError("mapping_changed")
    return row


async def prepare_run(
    db: Database,
    mapping: ValidatedMapping,
    run_id: UUID,
    job_id: UUID,
    plan: RunPlan,
    *,
    lease: LeaseProof | None = None,
) -> bytes | None:
    """First plan stores fingerprint and initial counts atomically; resume must match."""
    async with db.in_tenant(mapping.spec.tenant_id) as tx:
        await _lease_in_tx(tx, job_id, lease)
        row = await _run_row(tx, mapping, run_id, job_id)
        if bool(row["full_reconcile"]) != plan.full:
            raise MappingError("source_snapshot_changed")
        existing = row["source_fingerprint"]
        if existing is not None:
            if bytes(existing) != plan.fingerprint:
                raise MappingError("source_snapshot_changed")
            return bytes(row["checkpoint"]) if row["checkpoint"] is not None else None
        if row["checkpoint"] is not None:
            raise MappingError("source_snapshot_changed")
        await tx.execute(
            """UPDATE df.master_sync_runs SET source_fingerprint=$2,source_rows=$3,
                 invalid_rows=$4,duplicate_rows=$5,unchanged_skipped=$6,missing_in_source=$7,
                 problems_count=$8 WHERE id=$1""",
            run_id,
            plan.fingerprint,
            plan.source_rows,
            plan.invalid_rows,
            plan.duplicate_rows,
            plan.unchanged_skipped,
            plan.missing_in_source,
            plan.problems_count,
        )
        for seq, problem in enumerate(plan.problems, 1):
            # The digest is sufficient to correlate; raw identity values never appear here.
            await tx.execute(
                """INSERT INTO df.master_sync_problems
                   (tenant_id,run_id,seq,row_number,identity_value,property,code,message)
                   VALUES($1,$2,$3,$4,$5,$6,$7,$7)""",
                mapping.spec.tenant_id,
                run_id,
                seq,
                problem.row_number,
                problem.identity_digest.hex() if problem.identity_digest else "",
                problem.property_key,
                problem.code,
            )
        return None


async def commit_batch(
    db: Database,
    mapping: ValidatedMapping,
    run_id: UUID,
    job_id: UUID,
    plan: RunPlan,
    rows: tuple[PreparedRow, ...],
    outcomes: tuple[ItemOutcome, ...],
    checkpoint: bytes,
    *,
    master_key: Secret | None = None,
    master_key_previous: Secret | None = None,
    retain_identity: bool = False,
    lease: LeaseProof | None = None,
) -> None:
    """Check exact run and ordered checkpoint, apply state/count/problem writes in one tx."""
    spec = mapping.spec
    if (
        not rows
        or len(rows) > spec.batch_size
        or len(rows) != len(outcomes)
        or checkpoint != rows[-1].identity_digest
        or tuple(sorted({r.identity_digest for r in rows}))
        != tuple(r.identity_digest for r in rows)
        or tuple(x.index for x in outcomes) != tuple(range(len(rows)))
        or retain_identity
        and master_key is None
    ):
        raise MappingError("invalid_batch")
    if retain_identity and spec.delete_policy.mode != "mark":
        raise MappingError("identity_material_unavailable")
    by_digest = {r.identity_digest: r.payload_digest for r in plan.rows}
    if any(by_digest.get(r.identity_digest) != r.payload_digest for r in rows):
        raise MappingError("invalid_batch")
    async with db.in_tenant(spec.tenant_id) as tx:
        await _lease_in_tx(tx, job_id, lease)
        run = await _run_row(tx, mapping, run_id, job_id)
        if (
            run["source_fingerprint"] is None
            or bytes(run["source_fingerprint"]) != plan.fingerprint
        ):
            raise MappingError("source_snapshot_changed")
        old = run["checkpoint"]
        if old is not None and rows[0].identity_digest <= bytes(old):
            raise MappingError("checkpoint_conflict")
        # Only opt-in synthetic preparation uses material. The running
        # none-mode path neither loads a master key nor encrypts anything.
        ring = (
            await _identity_ring(tx, master_key, master_key_previous)
            if retain_identity and master_key is not None
            else None
        )
        counters = {"created": 0, "updated": 0, "unchanged": 0, "failed": 0}
        problems = int(run["problems_count"])
        for row, result in zip(rows, outcomes, strict=True):
            if result.status not in counters:
                raise MappingError("invalid_batch")
            counters[result.status] += 1
            if result.status == "failed":
                problems += 1
                if problems <= 5000:
                    await tx.execute(
                        """INSERT INTO df.master_sync_problems
                           (tenant_id,run_id,seq,row_number,identity_value,code,message)
                           VALUES($1,$2,$3,$4,$5,$6,$6)""",
                        spec.tenant_id,
                        run_id,
                        problems,
                        row.row_number,
                        row.identity_digest.hex(),
                        result.error_code,
                    )
                continue
            if result.record_id is None:
                raise MappingError("invalid_batch")
            envelope: tuple[object, ...] = (None,) * 10
            if ring is not None:
                envelope = seal_identity(ring, spec, row, run_id, job_id).sql_values()
            await tx.execute(
                """INSERT INTO df.master_sync_state
                   (tenant_id,master_sync_id,identity_digest,payload_digest,record_id,
                    marked_deleted,missing_since,identity_material_version,
                    identity_material_source_dataset_id,identity_material_config_digest,
                    identity_material_run_id,identity_material_job_id,identity_material_kek_id,
                    identity_material_wrapped_dek,identity_material_dek_nonce,
                    identity_material_nonce,identity_material_ciphertext)
                   VALUES($1,$2,$3,$4,$5,false,NULL,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15)
                   ON CONFLICT(tenant_id,master_sync_id,identity_digest) DO UPDATE SET
                   payload_digest=EXCLUDED.payload_digest,record_id=EXCLUDED.record_id,
                   last_written_at=clock_timestamp(),marked_deleted=false,missing_since=NULL,
                   identity_material_version=EXCLUDED.identity_material_version,
                   identity_material_source_dataset_id=EXCLUDED.identity_material_source_dataset_id,
                   identity_material_config_digest=EXCLUDED.identity_material_config_digest,
                   identity_material_run_id=EXCLUDED.identity_material_run_id,
                   identity_material_job_id=EXCLUDED.identity_material_job_id,
                   identity_material_kek_id=EXCLUDED.identity_material_kek_id,
                   identity_material_wrapped_dek=EXCLUDED.identity_material_wrapped_dek,
                   identity_material_dek_nonce=EXCLUDED.identity_material_dek_nonce,
                   identity_material_nonce=EXCLUDED.identity_material_nonce,
                   identity_material_ciphertext=EXCLUDED.identity_material_ciphertext""",
                spec.tenant_id,
                spec.id,
                row.identity_digest,
                row.payload_digest,
                result.record_id,
                *envelope,
            )
        await tx.execute(
            """UPDATE df.master_sync_runs SET sent=sent+$2,created=created+$3,
                 updated=updated+$4,unchanged_by_target=unchanged_by_target+$5,
                 failed=failed+$6,problems_count=$7,checkpoint=$8 WHERE id=$1""",
            run_id,
            len(rows),
            counters["created"],
            counters["updated"],
            counters["unchanged"],
            counters["failed"],
            problems,
            checkpoint,
        )


async def finish_none(
    db: Database,
    mapping: ValidatedMapping,
    run_id: UUID,
    job_id: UUID,
    plan: RunPlan,
    *,
    lease: LeaseProof | None = None,
) -> None:
    """No upstream deletion; mark only local missing_since after a complete verified run."""
    spec = mapping.spec
    if spec.delete_policy.mode != "none":
        raise MappingError("delete_mark_requires_existing_only_upsert")
    async with db.in_tenant(spec.tenant_id) as tx:
        await _lease_in_tx(tx, job_id, lease)
        row = await _run_row(tx, mapping, run_id, job_id)
        if (
            row["source_fingerprint"] is None
            or bytes(row["source_fingerprint"]) != plan.fingerprint
            or plan.rows
            and (
                row["checkpoint"] is None
                or bytes(row["checkpoint"]) < plan.rows[-1].identity_digest
            )
        ):
            raise MappingError("run_incomplete")
        # Reappearance also clears historical absence when the payload is unchanged.
        for offset in range(0, len(plan.seen_digests), 5000):
            await tx.execute(
                """UPDATE df.master_sync_state SET missing_since=NULL WHERE master_sync_id=$1
                   AND identity_digest=ANY($2::bytea[])""",
                spec.id,
                list(plan.seen_digests[offset : offset + 5000]),
            )
        # An invalid identity means absence cannot safely be distinguished from a key error.
        if plan.identity_complete and plan.missing_digests:
            for offset in range(0, len(plan.missing_digests), 5000):
                await tx.execute(
                    """UPDATE df.master_sync_state
                   SET missing_since=COALESCE(missing_since,clock_timestamp())
                   WHERE master_sync_id=$1 AND identity_digest=ANY($2::bytea[])""",
                    spec.id,
                    list(plan.missing_digests[offset : offset + 5000]),
                )
        await tx.execute(
            """UPDATE df.master_sync_runs SET status='succeeded',finished_at=clock_timestamp()
               WHERE id=$1""",
            run_id,
        )


async def read_missing_identity_material(
    db: Database,
    mapping: ValidatedMapping,
    missing: tuple[bytes, ...],
    master_key: Secret,
    *,
    master_key_previous: Secret | None = None,
) -> tuple[dict[str, object], ...]:
    """Prepare only; caller cannot send an unsafe mark without existing-only protocol support."""
    spec = mapping.spec
    if spec.delete_policy.mode != "mark":
        raise MappingError("identity_material_unavailable")
    if not missing:
        return ()
    async with db.in_tenant(spec.tenant_id) as tx:
        rows = await tx.fetch(
            """SELECT * FROM df.master_sync_state WHERE master_sync_id=$1
                 AND identity_digest=ANY($2::bytea[]) AND record_id IS NOT NULL
                 ORDER BY identity_digest""",
            spec.id,
            list(missing),
        )
        if len(rows) != len(set(missing)):
            raise MappingError("identity_material_unavailable")
        materials = tuple(load_material(r) for r in rows)
        ring = await _identity_ring(tx, master_key, master_key_previous)
        return tuple(
            open_identity(ring, spec, material, bytes(row["identity_digest"]))
            for row, material in zip(rows, materials, strict=True)
        )
