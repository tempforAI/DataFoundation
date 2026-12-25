"""PostgreSQL metadata discovery worker; current-generation atomic snapshot.

All remote I/O runs before the metadata transaction. A stale source or lost
lease never publishes objects. Failed batches retain the previous successful
snapshot. This module does not load business rows or wire an HTTP route.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

from datafoundation.config import Settings
from datafoundation.jobs.errors import JobFailed, JobNotNeeded, LeaseLost
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.store import Tx
from datafoundation.store.sealing import DecryptError

from .credentials import read_credential_epoch
from .drift import mark_drift
from .egress import EgressDenied, Rule, policy_from_settings
from .native_identity import BoundIdentity, parse_bound
from .postgres import Discovery, ProbeFailure, discover_postgres
from .repository import SourceConflict, load_password
from .source import PostgresConfig, SourceValidationError, parse_database_config
from .source_slots import SOURCE_SLOTS, SourceBusy, SourceCloseUnconfirmed

MAX_TABLES = 5000
MAX_COLUMNS = 100_000
MAX_PER_TABLE = 1000


@dataclass(frozen=True)
class Shape:
    columns: tuple[tuple[str, str], ...]
    primary_key: tuple[str, ...] = ()
    native_identity: BoundIdentity | None = None


def metadata_diff(
    previous: dict[tuple[str, str], Shape],
    current: dict[tuple[str, str], Shape],
    *,
    partial: bool,
) -> dict[str, Any]:
    added = sorted(current.keys() - previous.keys())
    removed = [] if partial else sorted(previous.keys() - current.keys())
    changed = []
    for key in sorted(previous.keys() & current.keys()):
        before, after = dict(previous[key].columns), dict(current[key].columns)
        add = sorted(after.keys() - before.keys())
        remove = [] if partial else sorted(before.keys() - after.keys())
        types = sorted(name for name in before.keys() & after.keys() if before[name] != after[name])
        pk_changed = previous[key].primary_key != current[key].primary_key and not partial
        before_identity, after_identity = (
            previous[key].native_identity,
            current[key].native_identity,
        )
        identity_changed = (
            not partial
            and before_identity is not None
            and after_identity is not None
            and before_identity != after_identity
        )
        if add or remove or types or pk_changed or identity_changed:
            changed.append(
                {
                    "schema": key[0],
                    "table": key[1],
                    "columns_added": add,
                    "columns_removed": remove,
                    "types_changed": types,
                    **({"primary_key_changed": True} if pk_changed else {}),
                    **({"native_identity_changed": True} if identity_changed else {}),
                }
            )
    return {
        "complete": not partial,
        "tables_added": added,
        "tables_removed": removed,
        "columns_changed": changed,
    }


async def _lease(tx: Tx, ctx: JobContext) -> None:
    ctx.ensure_lease()
    valid = await tx.fetchval(
        """SELECT true FROM df.df_jobs WHERE id=$1 AND tenant_id=$2 AND status='running'
        AND locked_by=$3 AND attempts=$4 AND locked_until>clock_timestamp() FOR UPDATE""",
        ctx.job.id,
        ctx.job.tenant_id,
        ctx.job.locked_by,
        ctx.job.attempts,
    )
    if valid is not True:
        raise LeaseLost(str(ctx.job.id))


async def _previous(
    tx: Tx, tenant: UUID, source: UUID, seq: int
) -> tuple[dict[tuple[str, str], Shape], bool]:
    batch = await tx.fetchrow(
        """SELECT id,truncated FROM df.source_discoveries
        WHERE tenant_id=$1 AND source_id=$2 AND seq<$3 AND status='succeeded'
        ORDER BY seq DESC LIMIT 1""",
        tenant,
        source,
        seq,
    )
    if batch is None:
        return {}, False
    rows = await tx.fetch(
        """SELECT o.schema_name,o.object_name,o.primary_key,o.native_identity::text,
        c.name,c.logical_type
        FROM df.source_objects o
        LEFT JOIN df.source_object_columns c ON c.tenant_id=o.tenant_id AND c.object_id=o.id
        WHERE o.tenant_id=$1 AND o.discovery_id=$2 ORDER BY o.schema_name,o.object_name,c.ordinal
        LIMIT 105001""",
        tenant,
        batch["id"],
    )
    if len(rows) > 105000:
        raise JobFailed("discovery_snapshot_limit")
    data: dict[tuple[str, str], list[tuple[str, str]]] = {}
    keys: dict[tuple[str, str], tuple[str, ...]] = {}
    identities: dict[tuple[str, str], BoundIdentity | None] = {}
    for row in rows:
        key = (row["schema_name"], row["object_name"])
        columns = data.setdefault(key, [])
        keys[key] = tuple(row.get("primary_key") or ())
        identities[key] = parse_bound(row.get("native_identity"))
        if row["name"] is not None:
            columns.append((row["name"], row["logical_type"]))
    return {
        key: Shape(tuple(value), keys[key], identities[key]) for key, value in data.items()
    }, bool(batch["truncated"])


async def _locked_batch(
    tx: Tx, ctx: JobContext, source: UUID, discovery: UUID, version: int
) -> int:
    row = await tx.fetchrow(
        """SELECT s.config_version,s.lifecycle,d.config_version AS tested,d.seq,d.status
        FROM df.sources s JOIN df.source_discoveries d ON d.tenant_id=s.tenant_id
        AND d.source_id=s.id WHERE s.tenant_id=$1 AND s.id=$2 AND d.id=$3 AND d.job_id=$4
        FOR UPDATE OF s,d""",
        ctx.job.tenant_id,
        source,
        discovery,
        ctx.job.id,
    )
    if row is None or row["status"] != "running":
        raise JobNotNeeded("discovery_batch_unavailable")
    if (
        row["config_version"] != version
        or row["tested"] != version
        or row["lifecycle"] == "deleted"
    ):
        raise JobNotNeeded("discovery_configuration_changed")
    return int(row["seq"])


async def persist_snapshot(
    tx: Tx,
    ctx: JobContext,
    source: UUID,
    discovery: UUID,
    version: int,
    result: Discovery,
) -> tuple[int, int, bool]:
    # Match the tenant->source/dataset ordering of policy and source writes.
    # Taking the write lock only at publication avoids remote I/O under lock.
    tenant = ctx.job.tenant_id
    if (
        await tx.fetchval(
            "SELECT id FROM df.tenants WHERE id=$1 AND status='active' FOR UPDATE", tenant
        )
        != tenant
    ):
        raise JobNotNeeded("tenant_unavailable")
    seq = await _locked_batch(tx, ctx, source, discovery, version)
    previous, partial_previous = await _previous(tx, ctx.job.tenant_id, source, seq)
    current: dict[tuple[str, str], Shape] = {}
    total = 0
    truncated = result.truncated or len(result.tables) > MAX_TABLES
    for table in result.tables[:MAX_TABLES]:
        ctx.ensure_lease()
        if total >= MAX_COLUMNS:
            truncated = True
            break
        limit = min(MAX_PER_TABLE, MAX_COLUMNS - total)
        columns = table.columns[:limit]
        truncated = truncated or len(table.columns) > limit
        # PG ordinal positions may be sparse after column drops; use stable sorted original order.
        columns = tuple(sorted(columns, key=lambda column: column.ordinal))
        key = (table.schema, table.name)
        if key in current or len(set(c.name for c in columns)) != len(columns):
            raise JobFailed("invalid_discovery_shape")
        names = {c.name for c in columns}
        primary_key = table.primary_key
        if len(set(primary_key)) != len(primary_key) or len(primary_key) > MAX_PER_TABLE:
            raise JobFailed("invalid_discovery_shape")
        if not set(primary_key) <= names:
            if len(table.columns) > limit:
                primary_key = ()
                truncated = True
            else:
                raise JobFailed("invalid_discovery_shape")
        if any(
            estimate is not None and (type(estimate) is not int or estimate < 0)
            for estimate in (table.row_estimate, table.bytes_estimate)
        ):
            raise JobFailed("invalid_discovery_shape")
        identity = (
            table.native_identity.bind(version) if table.native_identity is not None else None
        )
        current[key] = Shape(
            tuple((c.name, c.logical_type) for c in columns), primary_key, identity
        )
        oid = uuid4()
        kind = "view" if table.kind in ("v", "m") else "table"
        await tx.execute(
            """INSERT INTO df.source_objects(id,tenant_id,discovery_id,schema_name,
                object_name,object_kind,primary_key,comment,row_estimate,bytes_estimate,native_identity)
            VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb)""",
            oid,
            ctx.job.tenant_id,
            discovery,
            table.schema,
            table.name,
            kind,
            list(primary_key),
            table.comment[:1000],
            table.row_estimate,
            table.bytes_estimate,
            json.dumps(identity.json()) if identity is not None else None,
        )
        if columns:
            await tx.executemany(
                """INSERT INTO df.source_object_columns
                (tenant_id,object_id,ordinal,name,native_type,logical_type,nullable,comment)
                VALUES($1,$2,$3,$4,$5,$6,$7,$8)""",
                [
                    (
                        ctx.job.tenant_id,
                        oid,
                        i,
                        c.name,
                        c.native_type,
                        c.logical_type,
                        c.nullable,
                        c.comment[:1000],
                    )
                    for i, c in enumerate(columns, 1)
                ],
            )
        total += len(columns)
    diff = metadata_diff(previous, current, partial=truncated or partial_previous)
    await _lease(tx, ctx)
    # The current complete catalog is authoritative for exact registered
    # table/column absence even after a previously truncated discovery. It
    # cannot prove type/PK changes without a complete previous comparison.
    await mark_drift(
        tx,
        tenant,
        source,
        discovery,
        diff,
        current=(
            None
            if truncated
            else {
                key: frozenset(name for name, _ in shape.columns) for key, shape in current.items()
            }
        ),
        current_identity=(
            None if truncated else {key: shape.native_identity for key, shape in current.items()}
        ),
    )
    await _lease(tx, ctx)
    await tx.execute(
        """UPDATE df.source_discoveries SET status='succeeded',object_count=$2,column_count=$3,
        truncated=$4,warnings=$5::jsonb,diff=$6::jsonb,finished_at=clock_timestamp() WHERE id=$1""",
        discovery,
        len(current),
        total,
        truncated,
        json.dumps(["discovery_truncated"] if truncated else []),
        json.dumps(diff, ensure_ascii=False),
    )
    await tx.execute(
        """UPDATE df.sources SET discovery_status='succeeded',discovered_at=clock_timestamp(),
        updated_at=clock_timestamp() WHERE id=$1""",
        source,
    )
    # Keep five latest finished batches; do not delete a prior success if newer failures exist.
    await tx.execute(
        """DELETE FROM df.source_discoveries d WHERE tenant_id=$1 AND source_id=$2
        AND status<>'running' AND id NOT IN (
           SELECT id FROM df.source_discoveries WHERE tenant_id=$1 AND source_id=$2
           AND status<>'running' ORDER BY seq DESC LIMIT 5)
        AND id IS DISTINCT FROM (
           SELECT id FROM df.source_discoveries WHERE tenant_id=$1 AND source_id=$2
           AND status='succeeded' ORDER BY seq DESC LIMIT 1)""",
        ctx.job.tenant_id,
        source,
    )
    return len(current), total, truncated


async def fail_snapshot(
    tx: Tx,
    ctx: JobContext,
    source: UUID,
    discovery: UUID,
    category: str,
) -> None:
    await tx.fetchrow(
        "SELECT id FROM df.sources WHERE tenant_id=$1 AND id=$2 FOR UPDATE",
        ctx.job.tenant_id,
        source,
    )
    await _lease(tx, ctx)
    await tx.execute(
        """UPDATE df.source_discoveries SET status='failed',error_code=$5,
        error_message='',finished_at=clock_timestamp() WHERE tenant_id=$1 AND source_id=$2
        AND id=$3 AND job_id=$4 AND status='running'""",
        ctx.job.tenant_id,
        source,
        discovery,
        ctx.job.id,
        category,
    )
    await tx.execute(
        """UPDATE df.sources s SET discovery_status=CASE
        WHEN d.config_version=s.config_version THEN 'failed' ELSE 'stale' END,
        updated_at=clock_timestamp() FROM df.source_discoveries d
        WHERE s.tenant_id=$1 AND s.id=$2 AND s.lifecycle<>'deleted'
        AND d.id=$3 AND d.job_id=$4 AND d.tenant_id=s.tenant_id AND d.source_id=s.id
        AND d.status='failed' AND NOT EXISTS(
          SELECT 1 FROM df.source_discoveries newer
          WHERE newer.tenant_id=s.tenant_id AND newer.source_id=s.id AND newer.seq>d.seq)""",
        ctx.job.tenant_id,
        source,
        discovery,
        ctx.job.id,
    )


def register_discovery(registry: Registry, settings: Settings) -> None:
    async def handler(ctx: JobContext) -> dict[str, Any]:
        source = ctx.job.target_id
        try:
            discovery = UUID(ctx.job.payload["discovery_id"])
            version = ctx.job.payload["config_version"]
            if not isinstance(source, UUID) or type(version) is not int or version < 1:
                raise ValueError
        except (KeyError, ValueError, TypeError, AttributeError):
            raise JobFailed("invalid_discovery_job") from None
        ctx.ensure_lease()
        try:
            async with ctx.tenant() as tx:
                await _locked_batch(tx, ctx, source, discovery, version)
                row = await tx.fetchrow(
                    "SELECT type,config::text,credential_version,max_concurrency,updated_at "
                    "FROM df.sources WHERE id=$1",
                    source,
                )
                if row is None or row["type"] != "postgresql":
                    raise JobFailed("source_type_unsupported")
                config = parse_database_config(
                    "postgresql",
                    "single" if settings.deploy_mode == "single" else "saas",
                    json.loads(row["config"]),
                )
                if not isinstance(config, PostgresConfig):
                    raise JobFailed("source_type_unsupported")
                rules = await tx.fetch(
                    """SELECT kind,host,cidr::text FROM df.tenant_egress_rules
                    WHERE expires_at IS NULL OR expires_at>clock_timestamp() ORDER BY id""",
                )
                policy = policy_from_settings(
                    settings,
                    platform_allow=tuple(
                        Rule.parse(r["host"] or r["cidr"]) for r in rules if r["kind"] == "allow"
                    ),
                    platform_restrict=tuple(
                        Rule.parse(r["host"] or r["cidr"]) for r in rules if r["kind"] == "restrict"
                    ),
                )
            async with SOURCE_SLOTS.hold(ctx.job.tenant_id, source, row["max_concurrency"]):
                # Recheck the actual running job and exact source/egress after
                # waiting; no metastore transaction spans the source call.
                ctx.ensure_lease()
                async with ctx.tenant() as tx:
                    await _locked_batch(tx, ctx, source, discovery, version)
                    await _lease(tx, ctx)
                    fresh = await tx.fetchrow(
                        "SELECT type,config::text,credential_version,max_concurrency,updated_at "
                        "FROM df.sources WHERE id=$1",
                        source,
                    )
                    fresh_rules = await tx.fetch(
                        "SELECT kind,host,cidr::text FROM df.tenant_egress_rules "
                        "WHERE expires_at IS NULL OR expires_at>clock_timestamp() ORDER BY id"
                    )
                    if fresh != row or fresh_rules != rules:
                        raise JobNotNeeded("discovery_configuration_changed")
                    epoch = await read_credential_epoch(
                        tx, settings.master_key, settings.master_key_previous
                    )
                    password = await load_password(
                        tx,
                        ctx.job.tenant_id,
                        source,
                        row["credential_version"],
                        settings.master_key,
                        previous=settings.master_key_previous,
                    )
                    if (
                        await read_credential_epoch(
                            tx, settings.master_key, settings.master_key_previous
                        )
                        != epoch
                    ):
                        raise JobNotNeeded("discovery_configuration_changed")
                result = await discover_postgres(config, password, policy)
            async with ctx.tenant() as tx:
                if (
                    await read_credential_epoch(
                        tx, settings.master_key, settings.master_key_previous
                    )
                    != epoch
                ):
                    raise JobNotNeeded("discovery_configuration_changed")
                count, columns, truncated = await persist_snapshot(
                    tx, ctx, source, discovery, version, result
                )
        except JobNotNeeded:
            async with ctx.tenant() as tx:
                await fail_snapshot(tx, ctx, source, discovery, "configuration_changed")
            raise
        except (
            ProbeFailure,
            EgressDenied,
            SourceConflict,
            SourceValidationError,
            DecryptError,
            JobFailed,
            SourceBusy,
            SourceCloseUnconfirmed,
        ) as exc:
            category = (
                exc.category
                if isinstance(exc, (ProbeFailure, EgressDenied))
                else "source_busy"
                if isinstance(exc, SourceBusy)
                else "source_unreachable"
                if isinstance(exc, SourceCloseUnconfirmed)
                else "discovery_failed"
            )
            async with ctx.tenant() as tx:
                await fail_snapshot(tx, ctx, source, discovery, category)
            raise JobFailed(category) from None
        return {"object_count": count, "column_count": columns, "truncated": truncated}

    registry.register("source_discovery", handler, timeout=timedelta(minutes=10))
