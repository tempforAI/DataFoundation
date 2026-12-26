"""Reserved read-only admission for the first full run after an actual initial publication.

The immutable receipt is historical evidence, not current authorization or a
native observation. This module makes no source/native calls, durable writes,
registration, advancement or retry. It cannot authorize a replacement on its
own. Changed definitions, later replacements and missing history are refused.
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
from datafoundation.pipeline.sync_admission import SyncAdmissionInvalid, _run_id
from datafoundation.pipeline.sync_definition import SyncDefinition, prepare_definition
from datafoundation.pipeline.sync_initial_publication import _logical
from datafoundation.policy.decision import ColumnRule, PolicyError, PolicyPrincipal, decide
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Row, StoreError, Tx
from datafoundation.store.sealing import DecryptError


@dataclass(frozen=True)
class HistoricalInitialPublication:
    attempt_id: UUID
    run_id: UUID
    job_id: UUID
    audit_id: UUID
    target_id: UUID
    native_schema_id: int
    native_table_id: int
    native_table_uuid: UUID
    snapshot_id: int
    snapshot_time: datetime
    row_count: int
    file_count: int
    file_bytes: int
    publication_digest: str = field(repr=False)
    published_at: datetime
    historical_policy_version: int
    historical_authz_version: int


@dataclass(frozen=True)
class ExistingFullAdmission:
    tenant: UUID
    sync_id: UUID
    run_id: UUID
    job_id: UUID
    job_attempt: int
    owner: PolicyPrincipal = field(repr=False)
    sync_updated_at: datetime
    source_dataset_updated_at: datetime
    target_dataset_updated_at: datetime
    target_columns: tuple[tuple[UUID, datetime], ...] = field(repr=False)
    definition: SyncDefinition = field(repr=False)
    binding: PostgresBinding = field(repr=False)
    credential_epoch: CredentialEpoch = field(repr=False)
    plan: Rewritten = field(repr=False)
    names: tuple[str, ...] = field(repr=False)
    history: HistoricalInitialPublication = field(repr=False)


def _unavailable() -> SyncAdmissionInvalid:
    return SyncAdmissionInvalid("sync_existing_full_unavailable")


def _uuid(value: object) -> UUID:
    if not isinstance(value, UUID) or value.int == 0:
        raise _unavailable()
    return UUID(str(value))


async def _assert_db_lease(
    ctx: JobContext, tx: Tx, tenant: UUID, sync_id: UUID, run_id: UUID
) -> None:
    # A local lease event is not the actual database clock/owner. Repeat
    # this same bounded row observation just before returning the plan.
    if (
        await tx.fetchval(
            """SELECT 1 FROM df.df_jobs WHERE tenant_id=$1 AND id=$2 AND target_id=$3
           AND kind='sync_run' AND status='running' AND attempts=$4 AND locked_by=$5
           AND locked_until>=clock_timestamp()
           AND payload=jsonb_build_object('run_id',$6::uuid::text) FOR SHARE""",
            tenant,
            ctx.job.id,
            sync_id,
            ctx.job.attempts,
            ctx.job.locked_by,
            run_id,
        )
        != 1
    ):
        raise LeaseLost(str(ctx.job.id))


async def _history(ctx: JobContext, tx: Tx, tenant: UUID, sync_id: UUID, run_id: UUID) -> Row:
    # Keep the real tenant and current lease ahead of these row locks.
    await _assert_db_lease(ctx, tx, tenant, sync_id, run_id)
    # The current/prior jobs and definition/target rows have their actual
    # versions checked and share locked. Receipt and start rows are append-only:
    # do not request UPDATE/SHARE privilege on those tables. Historical
    # immutable receipt does not lock or prove a subsequent native snapshot.
    row = await tx.fetchrow(
        """SELECT s.owner_id,s.source_dataset_id,s.target_dataset_id,s.updated_at AS sync_stamp,
                  s.target_name,s.columns::text,s.primary_key,s.cursor_spec::text,s.filter,
                  s.delete_detection::text,s.schedule::text,s.chunk_rows,s.max_rows_per_run,
                  s.timeout_seconds,a.id AS attempt_id,a.run_id AS prior_run,a.job_id AS prior_job,
                  a.definition_sha256,a.source_generation_sha256,a.source_config_version,
                  p.audit_id,p.native_schema_id,p.native_table_id,p.native_table_uuid,
                  p.snapshot_id,p.snapshot_time,p.row_count,p.file_count,p.file_bytes,
                  p.publication_digest,p.published_at,p.policy_version,p.org_authz_version,
                  p.column_shape::text,d.updated_at AS target_stamp
           FROM df.syncs s
           JOIN df.sync_runs r ON r.tenant_id=s.tenant_id AND r.sync_id=s.id
           JOIN df.sync_initial_attempts a ON a.tenant_id=s.tenant_id AND a.sync_id=s.id
           JOIN df.sync_initial_publication_receipts p ON p.tenant_id=a.tenant_id
                AND p.attempt_id=a.id
           JOIN df.sync_runs prev ON prev.tenant_id=a.tenant_id AND prev.id=a.run_id
                AND prev.sync_id=a.sync_id AND prev.job_id=a.job_id
           JOIN df.df_jobs old_job ON old_job.tenant_id=a.tenant_id AND old_job.id=a.job_id
           JOIN df.datasets d ON d.tenant_id=s.tenant_id AND d.id=s.target_dataset_id
           WHERE s.tenant_id=$1 AND s.id=$2 AND r.id=$3 AND r.job_id=$4
             AND s.mode='full' AND s.enabled AND s.state='active' AND s.cursor_value IS NULL
             AND s.cursor_spec IS NULL AND cardinality(s.primary_key)=0
             AND s.last_run_id=a.run_id AND s.last_success_at=p.published_at
             AND s.target_dataset_id=a.target_dataset_id AND s.target_name=a.target_name
             AND s.source_dataset_id=a.source_dataset_id AND s.owner_id=a.owner_id
             AND r.id<>a.run_id AND r.job_id<>a.job_id AND r.status='running' AND r.mode='full'
             AND r.trigger='manual' AND r.started_at>=p.published_at
             AND r.finished_at IS NULL AND r.duration_ms IS NULL AND r.rows_read=0
             AND r.rows_inserted=0 AND r.rows_updated=0 AND r.rows_soft_deleted=0
             AND r.cast_failures=0 AND r.cursor_before IS NULL AND r.cursor_after IS NULL
             AND cardinality(r.snapshot_ids)=0 AND r.bytes_written=0 AND r.chunks_done=0
             AND r.warnings='[]'::jsonb AND r.error_code='' AND r.error_message=''
             AND a.input_rows=p.row_count AND p.version=1
             AND prev.status='succeeded' AND prev.mode='full'
             AND prev.rows_read=p.row_count AND prev.rows_inserted=p.row_count
             AND prev.rows_updated=0 AND prev.rows_soft_deleted=0 AND prev.cast_failures=0
             AND prev.snapshot_ids=ARRAY[p.snapshot_id] AND prev.bytes_written=p.file_bytes
             AND prev.chunks_done=1 AND prev.finished_at=p.published_at
             AND prev.cursor_before IS NULL AND prev.cursor_after IS NULL
             AND prev.started_at<=p.snapshot_time AND p.snapshot_time<=prev.finished_at
             AND prev.duration_ms=floor(extract(epoch FROM
                    (prev.finished_at-prev.started_at))*1000)::integer
             AND prev.warnings='[]'::jsonb AND prev.error_code='' AND prev.error_message=''
             AND old_job.kind='sync_run' AND old_job.target_id=s.id AND old_job.status='done'
             AND old_job.attempts=a.job_attempt AND old_job.locked_until IS NULL
             AND old_job.locked_by<>'' AND old_job.last_error=''
             AND p.result=jsonb_build_object(
                 'initial_attempt_id',a.id::text,'target_dataset_id',a.target_dataset_id::text,
                 'run_id',a.run_id::text,'snapshot_id',p.snapshot_id,'rows',p.row_count,
                 'bytes_written',p.file_bytes,'publication_digest',p.publication_digest)
             AND old_job.payload=jsonb_build_object('run_id',a.run_id::text)
             AND old_job.result=p.result AND old_job.finished_at>=p.published_at
             AND EXISTS(SELECT 1 FROM df.audit_log l WHERE l.tenant_id=a.tenant_id
                  AND l.id=p.audit_id AND l.actor_kind='system' AND l.actor_id='' """
        """AND l.actor_name=''
                  AND l.action='sync.initial_publish' AND l.target_type='dataset'
                  AND l.target_id=a.target_dataset_id::text AND l.target_name='raw.'||a.target_name
                  AND l.outcome='ok' AND l.detail=p.result AND l.before IS NULL AND l.after IS NULL
                  AND l.occurred_at>=prev.finished_at AND l.occurred_at<=old_job.finished_at)
             AND d.space='raw' AND d.name=s.target_name AND d.kind='lake'
             AND d.storage='ducklake' AND d.origin='sync' AND d.source_id IS NULL
             AND d.owner_id=s.owner_id AND d.view_sql IS NULL AND d.schema_drift IS NULL
             AND NOT d.upstream_deleted AND NOT d.api_has_required_params
             AND cardinality(d.primary_key)=0 AND cardinality(d.required_filters)=0
             AND d.last_snapshot_id=p.snapshot_id AND d.last_loaded_at=p.snapshot_time
             AND d.row_estimate=p.row_count AND d.quality_status='unknown'
             AND d.physical=jsonb_build_object('native_identity',jsonb_build_object(
                 'schema_id',p.native_schema_id,'table_id',p.native_table_id,
                 'table_uuid',p.native_table_uuid::text))
           FOR SHARE OF s,r,prev,old_job,d""",
        tenant,
        sync_id,
        run_id,
        ctx.job.id,
    )
    if row is None:
        raise _unavailable()
    return row


def _columns(row: Row, definition: SyncDefinition) -> list[list[object]]:
    # Exact current definition and historical receipt column list; this is
    # expected metadata only, never proof of current native schema/contents.
    columns: list[list[object]] = [
        [
            c.target,
            _logical(c.engine_type),
            c.engine_type,
            c.sensitivity,
            c.semantic_type,
            False,
            str(c.source_id),
            c.source_name,
        ]
        for c in definition.columns
    ]
    columns.extend(
        [
            ["_df_loaded_at", "timestamptz", "TIMESTAMPTZ", "secret", None, True, None, None],
            ["_df_run_id", "uuid", "UUID", "secret", None, True, None, None],
        ]
    )
    if not 3 <= len(columns) <= 130 or json.loads(row["column_shape"]) != columns:
        raise _unavailable()
    return columns


async def _target_shape(
    tx: Tx, tenant: UUID, sync_id: UUID, row: Row, definition: SyncDefinition
) -> tuple[tuple[UUID, datetime], ...]:
    expected = _columns(row, definition)
    target = row["target_dataset_id"]
    source = row["source_dataset_id"]
    actual = await tx.fetch(
        """SELECT id,updated_at,ordinal,name,logical_type,engine_type,sensitivity,semantic_type,
                  is_system,source_column,nullable,mask_fn,sensitivity_pending,
                  sensitivity_auto_raised,suspected_credential,deprecated,removed_at
           FROM df.dataset_columns WHERE tenant_id=$1 AND dataset_id=$2
           ORDER BY ordinal LIMIT 131 FOR SHARE""",
        tenant,
        target,
    )
    if len(actual) != len(expected):
        raise _unavailable()
    stamps: list[tuple[UUID, datetime]] = []
    for ordinal, (col, exp_col) in enumerate(zip(actual, expected, strict=True), 1):
        if (
            col["ordinal"] != ordinal
            or [
                col[k]
                for k in (
                    "name",
                    "logical_type",
                    "engine_type",
                    "sensitivity",
                    "semantic_type",
                    "is_system",
                )
            ]
            != exp_col[:6]
            or col["source_column"] != (exp_col[7] if exp_col[5] is False else "")
            or col["nullable"] is not True
            or col["mask_fn"] is not None
            or col["removed_at"] is not None
            or any(
                col[k] is not False
                for k in (
                    "sensitivity_pending",
                    "sensitivity_auto_raised",
                    "suspected_credential",
                    "deprecated",
                )
            )
        ):
            raise _unavailable()
        stamps.append((_uuid(col["id"]), col["updated_at"]))
    source_rows = await tx.fetch(
        """SELECT id,name,logical_type,engine_type,sensitivity,semantic_type
           FROM df.dataset_columns WHERE tenant_id=$1 AND dataset_id=$2 AND id=ANY($3::uuid[])
             AND NOT is_system AND NOT sensitivity_pending AND NOT sensitivity_auto_raised
             AND NOT suspected_credential AND NOT deprecated AND removed_at IS NULL
             AND mask_fn IS NULL FOR SHARE""",
        tenant,
        source,
        [c.source_id for c in definition.columns],
    )
    current = {r["id"]: r for r in source_rows}
    if len(source_rows) != len(definition.columns) or len(current) != len(definition.columns):
        raise _unavailable()
    for c in definition.columns:
        real = current.get(c.source_id)
        if real is None or (
            real["name"],
            real["logical_type"],
            real["engine_type"],
            real["sensitivity"],
            real["semantic_type"],
        ) != (
            c.source_name,
            _logical(c.engine_type),
            c.engine_type,
            c.sensitivity,
            c.semantic_type,
        ):
            raise _unavailable()
    edges = await tx.fetch(
        """SELECT from_type,from_id,to_type,to_id FROM df.lineage_edges
           WHERE tenant_id=$1 AND via_type='sync' AND via_id=$2 LIMIT 2 FOR SHARE""",
        tenant,
        str(sync_id),
    )
    if [tuple(e.values()) for e in edges] != [("dataset", str(source), "dataset", str(target))]:
        raise _unavailable()
    lineage = await tx.fetch(
        """SELECT to_dataset_id,to_column,from_dataset_id,from_column,kind
           FROM df.lineage_columns WHERE tenant_id=$1 AND via_type='sync' AND via_id=$2
           LIMIT 129 FOR SHARE""",
        tenant,
        str(sync_id),
    )
    if len(lineage) != len(definition.columns) or {tuple(e.values()) for e in lineage} != {
        (target, c.target, source, c.source_name, "direct") for c in definition.columns
    }:
        raise _unavailable()
    return tuple(stamps)


async def _prepare_tx(
    ctx: JobContext, settings: Settings, tx: Tx, tenant: UUID, sync_id: UUID, run_id: UUID
) -> ExistingFullAdmission:
    state = await tx.fetchrow(
        """SELECT status,lake_enabled,lake_quota_bytes,lake_table_limit,lake_bytes_used,
                  lake_table_count,policy_version,org_authz_version
           FROM df.tenants WHERE id=$1 FOR SHARE""",
        tenant,
    )
    if (
        state is None
        or state["status"] != "active"
        or state["lake_enabled"] is not True
        or state["lake_quota_bytes"] is not None
        or state["lake_table_limit"] < 1
        or state["lake_table_count"] != 1
    ):
        raise _unavailable()
    row = await _history(ctx, tx, tenant, sync_id, run_id)
    target, source, owner = row["target_dataset_id"], row["source_dataset_id"], row["owner_id"]
    if (
        state["lake_bytes_used"] != row["file_bytes"]
        or (
            await tx.fetchval(
                "SELECT count(*) FROM df.datasets WHERE tenant_id=$1 AND kind='lake'", tenant
            )
            != 1
        )
        or (
            await tx.fetchval(
                """SELECT EXISTS(SELECT 1 FROM df.grants WHERE tenant_id=$1 AND
               (resource_type='all' OR (resource_type='space' AND resource_ref='raw')
                OR (resource_type='dataset' AND resource_ref=$2)))""",
                tenant,
                str(target),
            )
            is not False
        )
    ):
        raise _unavailable()
    # Fresh current owner permissions independent from historical receipt.
    snapshot = await load_snapshot_tx(tx, tenant, owner, "web", dataset_ids=frozenset({source}))
    target_snapshot = await load_snapshot_tx(
        tx, tenant, owner, "web", dataset_ids=frozenset({target})
    )
    principal = snapshot.principal
    if (
        principal.kind != "member"
        or principal.user_id != owner
        or principal.account_role != "owner"
        or principal != target_snapshot.principal
        or principal.policy_version != state["policy_version"]
        or principal.authz_version != state["org_authz_version"]
        or len(target_snapshot.datasets) != 1
        or target_snapshot.datasets[0].id != target
    ):
        raise _unavailable()
    features = await _features(tx, principal)
    now = await tx.fetchval("SELECT clock_timestamp()")
    if type(now) is not datetime or now.utcoffset() is None:
        raise _unavailable()
    target_spec = target_snapshot.datasets[0]
    for action in ("write", "manage"):
        decision = decide(principal, target_spec, action, target_snapshot.grants, now)
        if not decision.allowed or decision.relations or decision.rows != exp.true():
            raise _unavailable()
        if any(
            decision.cols.get(c.id) != ColumnRule.VISIBLE
            for c in target_spec.columns
            if not c.name.startswith("_")
        ):
            raise _unavailable()
    entries, fingerprints = await collect_postgres_entries(tx, tenant, snapshot, settings)
    if len(entries) != 1 or len(fingerprints) != 1:
        raise _unavailable()
    logical, mounted = next(iter(entries.items()))
    source_meta = await tx.fetchrow(
        """SELECT updated_at,upstream_deleted FROM df.datasets WHERE tenant_id=$1 AND id=$2
           AND kind='federated' AND origin='table' AND schema_drift IS NULL FOR SHARE""",
        tenant,
        source,
    )
    binding = mounted.postgres
    if (
        source_meta is None
        or source_meta["upstream_deleted"] is not False
        or source_meta["updated_at"] != mounted.dataset_updated_at
        or binding is None
        or binding.dataset != source
        or binding.version != row["source_config_version"]
        or mounted.entry.dataset.id != source
    ):
        raise _unavailable()
    generation = hashlib.sha256(
        json.dumps(fingerprints, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode(
            "ascii"
        )
    ).hexdigest()
    draft = {
        "target_name": row["target_name"],
        "mode": "full",
        "columns": json.loads(row["columns"]),
        "primary_key": list(row["primary_key"]),
        "filter": row["filter"],
        "delete_detection": json.loads(row["delete_detection"]),
        "schedule": json.loads(row["schedule"]),
        "chunk_rows": row["chunk_rows"],
        "max_rows_per_run": row["max_rows_per_run"],
        "timeout_seconds": row["timeout_seconds"],
    }
    safe = await tx.fetch(
        """SELECT id FROM df.dataset_columns WHERE tenant_id=$1 AND dataset_id=$2
           AND NOT is_system AND NOT sensitivity_pending AND NOT sensitivity_auto_raised
           AND NOT suspected_credential AND NOT deprecated AND removed_at IS NULL """
        "AND mask_fn IS NULL",
        tenant,
        source,
    )
    definition = prepare_definition(
        draft,
        entry=mounted.entry,
        owner=principal,
        features=features,
        grants=snapshot.grants,
        now=now,
        eligible_columns=frozenset(r["id"] for r in safe),
        source_generation=generation,
    )
    if (
        definition.digest() != row["definition_sha256"]
        or generation != row["source_generation_sha256"]
        or definition.mode != "full"
        or definition.primary_key
        or definition.initial_window is not None
        or definition.cursor_source_id is not None
        or any(c.sensitivity not in {"public", "internal"} for c in definition.columns)
    ):
        raise _unavailable()
    names = tuple(c.source_name for c in definition.columns)
    entry = mounted.entry
    ast = exp.select(*(exp.column(n, quoted=True) for n in names)).from_(
        exp.Table(
            this=exp.to_identifier(entry.dataset.name, quoted=True),
            db=exp.to_identifier(entry.dataset.space, quoted=True),
        )
    )
    plan = rewrite(
        ast.sql(dialect="duckdb", identify=True, comments=False),
        {logical: entry},
        principal,
        snapshot.grants,
        now,
        purpose="query",
        max_rows=min(10_000, definition.max_rows_per_run),
    )
    if (
        plan.datasets != (logical,)
        or plan.visible_relations
        or any(plan.output_masks)
        or set(plan.referenced_columns) != {(logical, n, "visible") for n in names}
    ):
        raise _unavailable()
    target_stamps = await _target_shape(tx, tenant, sync_id, row, definition)
    read_epoch = await read_credential_epoch(tx, settings.master_key, settings.master_key_previous)
    epoch = await read_credential_epoch(
        tx, settings.master_key, settings.master_key_previous, for_write=True
    )
    if (
        epoch != read_epoch
        or epoch.phase != "stable"
        or epoch.active != 1
        or epoch.current != 1
        or epoch.previous is not None
    ):
        raise _unavailable()
    history = HistoricalInitialPublication(
        _uuid(row["attempt_id"]),
        _uuid(row["prior_run"]),
        _uuid(row["prior_job"]),
        _uuid(row["audit_id"]),
        _uuid(target),
        row["native_schema_id"],
        row["native_table_id"],
        _uuid(row["native_table_uuid"]),
        row["snapshot_id"],
        row["snapshot_time"],
        row["row_count"],
        row["file_count"],
        row["file_bytes"],
        row["publication_digest"],
        row["published_at"],
        row["policy_version"],
        row["org_authz_version"],
    )
    await _assert_db_lease(ctx, tx, tenant, sync_id, run_id)
    # This is metadata expectation only. Real latest native attestation and
    # actual source EOF, raw lock, per-run start and future owning lifecycle
    # must all be proved separately before any mutation.
    return ExistingFullAdmission(
        _uuid(tenant),
        _uuid(sync_id),
        _uuid(run_id),
        _uuid(ctx.job.id),
        ctx.job.attempts,
        principal,
        row["sync_stamp"],
        mounted.dataset_updated_at,
        row["target_stamp"],
        target_stamps,
        definition,
        binding,
        epoch,
        plan,
        names,
        history,
    )


async def prepare_existing_full_admission(
    ctx: JobContext, settings: Settings
) -> ExistingFullAdmission:
    """Fresh bounded metadata observation; no native call, durable write or retry."""
    if (
        type(ctx) is not JobContext
        or settings.role is not Role.WORKER
        or settings.tier != 2
        or settings.deploy_mode != "single"
        or ctx.job.kind != "sync_run"
        or not isinstance(ctx.job.target_id, UUID)
    ):
        raise _unavailable()
    ctx.ensure_lease()
    tenant, sync_id, run_id = ctx.job.tenant_id, ctx.job.target_id, _run_id(ctx)
    try:
        async with ctx.tenant() as tx:
            result = await _prepare_tx(ctx, settings, tx, tenant, sync_id, run_id)
            ctx.ensure_lease()
    except (LeaseLost, SyncAdmissionInvalid):
        raise
    except (
        PolicyError,
        GatewayError,
        DecryptError,
        StoreError,
        ValueError,
        TypeError,
        KeyError,
        StopIteration,
    ):
        raise _unavailable() from None
    ctx.ensure_lease()
    return result


async def verify_existing_full_admission(
    ctx: JobContext, settings: Settings, original: ExistingFullAdmission
) -> None:
    if type(original) is not ExistingFullAdmission:
        raise _unavailable()
    if await prepare_existing_full_admission(ctx, settings) != original:
        raise SyncAdmissionInvalid("sync_source_changed")
