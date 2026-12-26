"""Worker-owned initial PostgreSQL sync read admission (reserved component).

No route, registration, source I/O, lake write or eventual task success is
implemented here. It binds an existing actual running queue attempt and run
row to freshly checked owner ACL, source generation, columns, current epoch
and the real gateway rewrite. Only a first-run complete bounded read can use
this initial plan; never use a cached cursor as an authoritative native witness.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from sqlglot import exp

from datafoundation.config import Role, Settings
from datafoundation.connect.credentials import CredentialEpoch, read_credential_epoch
from datafoundation.connect.master_sync.coordinator import _features
from datafoundation.gateway.pg_publisher import collect_postgres_entries
from datafoundation.gateway.registry import PostgresBinding
from datafoundation.gateway.rewrite import GatewayError, Rewritten, rewrite
from datafoundation.jobs.errors import LeaseLost
from datafoundation.jobs.registry import JobContext
from datafoundation.pipeline.sync_definition import SyncDefinition, prepare_definition
from datafoundation.policy.decision import PolicyError, PolicyPrincipal
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Tx
from datafoundation.store.sealing import DecryptError


class SyncAdmissionInvalid(ValueError):
    def __init__(self, code: str = "sync_source_unavailable") -> None:
        super().__init__(code)
        self.code = code


def _run_id(ctx: JobContext) -> UUID:
    payload = ctx.job.payload
    try:
        if set(payload) != {"run_id"} or not isinstance(payload["run_id"], str):
            raise SyncAdmissionInvalid()
        value = UUID(payload["run_id"])
        if value.int == 0 or str(value) != payload["run_id"]:
            raise SyncAdmissionInvalid()
        return value
    except (TypeError, ValueError, AttributeError):
        raise SyncAdmissionInvalid() from None


@dataclass(frozen=True)
class SyncAdmission:
    tenant: UUID
    sync_id: UUID
    run_id: UUID
    job_id: UUID
    job_attempt: int
    owner: PolicyPrincipal = field(repr=False)
    sync_updated_at: datetime
    dataset_updated_at: datetime
    target_dataset_id: UUID | None
    definition: SyncDefinition = field(repr=False)
    binding: PostgresBinding = field(repr=False)
    credential_epoch: CredentialEpoch = field(repr=False)
    plan: Rewritten = field(repr=False)
    names: tuple[str, ...] = field(repr=False)


async def prepare_initial_sync_read(ctx: JobContext, settings: Settings) -> SyncAdmission:
    """Compile real authorized projection/order/predicate from the stored definition.

    No partial page is authorized; the later bounded native reader must prove
    actual EOF rather than interpreting an interactive LIMIT as completeness.
    Cursor types beyond initial integer and all subsequent runs remain out of
    scope until the actual native persisted checkpoint is read and bound.
    """
    if (
        type(ctx) is not JobContext
        or settings.role is not Role.WORKER
        or settings.tier != 2
        or ctx.job.kind != "sync_run"
        or not isinstance(ctx.job.target_id, UUID)
    ):
        raise SyncAdmissionInvalid()
    ctx.ensure_lease()
    run_id = _run_id(ctx)
    tenant, sync_id = ctx.job.tenant_id, ctx.job.target_id
    async with ctx.tenant() as tx:
        return await _prepare_initial_sync_read_tx(ctx, settings, tx, run_id, tenant, sync_id)


async def _prepare_initial_sync_read_tx(
    ctx: JobContext,
    settings: Settings,
    tx: Tx,
    run_id: UUID,
    tenant: UUID,
    sync_id: UUID,
) -> SyncAdmission:
    # Same tenant policy lock before the job and definition locks. The outer
    # native-start writer may already hold the tenant row exclusively.
    if await tx.fetchval("SELECT id FROM df.tenants WHERE id=$1 FOR SHARE", tenant) != tenant:
        raise SyncAdmissionInvalid("permission_denied")
    current_job = await tx.fetchrow(
        """SELECT payload::text FROM df.df_jobs WHERE id=$1 AND tenant_id=$2
           AND target_id=$3 AND kind='sync_run' AND status='running'
           AND locked_by=$4 AND attempts=$5 AND locked_until>=clock_timestamp() FOR SHARE""",
        ctx.job.id,
        tenant,
        sync_id,
        ctx.job.locked_by,
        ctx.job.attempts,
    )
    if current_job is None or json.loads(current_job["payload"]) != {"run_id": str(run_id)}:
        raise LeaseLost(str(ctx.job.id))
    row = await tx.fetchrow(
        """SELECT s.source_dataset_id,s.owner_id,s.updated_at,s.target_name,s.target_dataset_id,
                  s.mode,s.columns::text,s.primary_key,s.cursor_spec::text,s.filter,
                  s.delete_detection::text,s.schedule::text,s.chunk_rows,s.max_rows_per_run,
                  s.timeout_seconds
           FROM df.syncs s JOIN df.sync_runs r ON r.tenant_id=s.tenant_id AND r.sync_id=s.id
           WHERE s.tenant_id=$1 AND s.id=$2 AND r.id=$3 AND r.job_id=$4
             AND r.status='running' AND r.mode=s.mode AND s.enabled AND s.state='active'
             AND s.last_run_id IS NULL AND s.last_success_at IS NULL AND s.cursor_value IS NULL
             AND r.chunks_done=0 AND cardinality(r.snapshot_ids)=0
             AND r.rows_read=0 AND r.rows_inserted=0 AND r.rows_updated=0
           FOR SHARE OF s,r""",
        tenant,
        sync_id,
        run_id,
        ctx.job.id,
    )
    if row is None:
        raise SyncAdmissionInvalid("sync_checkpoint_required")
    source, owner = row["source_dataset_id"], row["owner_id"]
    try:
        snapshot = await load_snapshot_tx(tx, tenant, owner, "web", dataset_ids=frozenset({source}))
        features = await _features(tx, snapshot.principal)
        current = await tx.fetchval("SELECT clock_timestamp()")
        entries, fingerprints = await collect_postgres_entries(tx, tenant, snapshot, settings)
        if len(entries) != 1 or len(fingerprints) != 1:
            raise SyncAdmissionInvalid()
        logical, mounted = next(iter(entries.items()))
        entry = mounted.entry
        binding = mounted.postgres
        if binding is None or binding.dataset != source or entry.dataset.id != source:
            raise SyncAdmissionInvalid()
        generation = hashlib.sha256(
            json.dumps(
                fingerprints, ensure_ascii=True, sort_keys=True, separators=(",", ":")
            ).encode("ascii")
        ).hexdigest()
        columns = await tx.fetch(
            """SELECT id FROM df.dataset_columns WHERE tenant_id=$1 AND dataset_id=$2
               AND removed_at IS NULL AND NOT is_system AND NOT sensitivity_pending
               AND NOT suspected_credential""",
            tenant,
            source,
        )
        draft = {
            "target_name": row["target_name"],
            "mode": row["mode"],
            "columns": json.loads(row["columns"]),
            "primary_key": list(row["primary_key"]),
            "filter": row["filter"],
            "delete_detection": json.loads(row["delete_detection"]),
            "schedule": json.loads(row["schedule"]),
            "chunk_rows": row["chunk_rows"],
            "max_rows_per_run": row["max_rows_per_run"],
            "timeout_seconds": row["timeout_seconds"],
        }
        if row["cursor_spec"] is not None:
            draft["cursor"] = json.loads(row["cursor_spec"])
        definition = prepare_definition(
            draft,
            entry=entry,
            owner=snapshot.principal,
            features=features,
            grants=snapshot.grants,
            now=current,
            eligible_columns=frozenset(c["id"] for c in columns),
            source_generation=generation,
        )
        names = tuple(column.source_name for column in definition.columns)
        ast = exp.select(*(exp.column(name, quoted=True) for name in names)).from_(
            exp.Table(
                this=exp.to_identifier(entry.dataset.name, quoted=True),
                db=exp.to_identifier(entry.dataset.space, quoted=True),
            ),
        )
        window = definition.initial_window
        if window is not None:
            # First restricted real source adapter: integer cursor only.
            if window.checkpoint.kind != "integer":
                raise SyncAdmissionInvalid("sync_cursor_invalid")
            cursor_column = next(
                c.source_name
                for c in definition.columns
                if c.source_id == definition.cursor_source_id
            )
            right = exp.Literal.number(window.lower.encoded())
            left = exp.column(cursor_column, quoted=True)
            predicate: exp.Expression = (
                exp.GT(this=left, expression=right)
                if window.operator == ">"
                else exp.GTE(this=left, expression=right)
            )
            # Keep a NULL cursor in the same actual result rather than
            # silently losing it to SQL's three-valued comparison. The
            # complete typed reader will refuse any NULL cursor before a
            # target write; no separate inconsistent preflight query.
            predicate = exp.Or(
                this=predicate,
                expression=exp.Is(
                    this=exp.column(cursor_column, quoted=True), expression=exp.Null()
                ),
            )
            ast = ast.where(predicate).order_by(
                exp.Ordered(this=exp.column(cursor_column, quoted=True), desc=False)
            )
        plan = rewrite(
            ast.sql(dialect="duckdb", identify=True, comments=False),
            {logical: entry},
            snapshot.principal,
            snapshot.grants,
            current,
            purpose="query",
            max_rows=min(10_000, definition.max_rows_per_run),
        )
        if (
            plan.datasets != (logical,)
            or plan.visible_relations
            or any(plan.output_masks)
            or set(plan.referenced_columns) != {(logical, name, "visible") for name in names}
        ):
            raise SyncAdmissionInvalid("permission_denied")
        epoch = await read_credential_epoch(tx, settings.master_key, settings.master_key_previous)
    except SyncAdmissionInvalid:
        raise
    except (
        PolicyError,
        GatewayError,
        DecryptError,
        ValueError,
        TypeError,
        KeyError,
        StopIteration,
    ):
        raise SyncAdmissionInvalid("permission_denied") from None
    return SyncAdmission(
        tenant,
        sync_id,
        run_id,
        ctx.job.id,
        ctx.job.attempts,
        snapshot.principal,
        row["updated_at"],
        mounted.dataset_updated_at,
        row["target_dataset_id"],
        definition,
        binding,
        epoch,
        plan,
        names,
    )


async def verify_initial_sync_read(
    ctx: JobContext, settings: Settings, original: SyncAdmission
) -> None:
    """Repeat actual lease, source, definition, policy and epoch checks; no stale cache."""
    fresh = await prepare_initial_sync_read(ctx, settings)
    # Rewritten parameter mappings and the owner principal are value-comparable;
    # no call-site can supply a replacement source or user SQL after admission.
    if fresh != original:
        raise SyncAdmissionInvalid("sync_source_changed")
    ctx.ensure_lease()
