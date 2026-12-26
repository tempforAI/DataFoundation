"""Query CSV/XLSX submission and lease-bound streaming worker, not app-wired yet.

Only immutable file_snapshot inputs are published. No unsupported source,
arbitrary path, audit/master-sync export, or unsupported route is exposed here.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

from datafoundation.audit.oplog import Actor, record
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.engine.worker import await_owned_thread
from datafoundation.gateway.access import AccessRecord, append_access, sql_hash
from datafoundation.gateway.file_publisher import collect_file_entries
from datafoundation.gateway.registry import MountedDataset
from datafoundation.gateway.rewrite import GatewayError, Rewritten, rewrite
from datafoundation.gateway.service import (
    QueryService,
    _active_session,
    _current_catalog,
    _details,
    _error_code,
    _status,
)
from datafoundation.jobs.errors import JobFailed, JobNotNeeded, LeaseLost
from datafoundation.jobs.queue import enqueue
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.policy.repository import Snapshot, load_snapshot_tx
from datafoundation.store import Tx
from datafoundation.tenancy.principal import Principal

from .embedded import stream_embedded_export
from .execution import stream_worker_csv
from .files import MAX_BYTES, MAX_ROWS, Artifact, discard_artifact
from .repository import authorize_query_export


@dataclass(frozen=True)
class QueuedExport:
    id: UUID
    job_id: UUID


async def submit_query_csv(
    service: QueryService,
    p: Principal,
    sql: str,
    request_id: UUID,
    *,
    format: Literal["csv", "xlsx"] = "csv",
) -> QueuedExport:
    """Caller must expose this only when the actual worker registry is wired."""
    if format not in {"csv", "xlsx"}:
        raise GatewayError("validation_failed", "unsupported export format")
    eid = uuid4()
    try:
        async with service.db.in_tenant(p.tenant_id) as tx:
            admitted = await authorize_query_export(service, tx, p, sql)
            spec = json.dumps(
                {
                    "sql": sql,
                    "session_id": str(p.session_id),
                    "policy_version": admitted.policy_version,
                    "authz_version": admitted.authz_version,
                }
            )
            job_id = await enqueue(
                tx,
                tenant_id=p.tenant_id,
                kind="export_run",
                idempotency_key=f"export:{p.tenant_id}:{eid}",
                target_id=eid,
                requested_by=p.user_id,
                max_attempts=1,
            )
            if job_id is None:
                raise GatewayError("internal_error", "export job conflict")
            await tx.execute(
                """INSERT INTO df.exports(id,tenant_id,requested_by,kind,format,
                    spec,job_id,request_id)
                VALUES($1,$2,$3,'query',$4,$5::jsonb,$6,$7)""",
                eid,
                p.tenant_id,
                p.user_id,
                format,
                spec,
                job_id,
                request_id,
            )
            await record(
                tx,
                tenant_id=p.tenant_id,
                action="export.create",
                actor=Actor("member", str(p.user_id), p.name),
                target_type="export",
                target_id=str(eid),
                detail={"format": format, "kind": "query"},
                request_id=request_id,
            )
            return QueuedExport(eid, job_id)
    except GatewayError as exc:
        try:
            async with service.db.in_tenant(p.tenant_id) as tx:
                await append_access(
                    tx,
                    AccessRecord(
                        p.tenant_id,
                        p.user_id,
                        p.name,
                        request_id,
                        eid,
                        service.clock.now(),
                        0,
                        sql,
                        purpose="export",
                        export_id=eid,
                        status=_status(exc.code),
                        error_code=exc.code,
                    ),
                )
        except Exception:
            raise GatewayError("audit_unavailable", "audit unavailable") from None
        raise
    except Exception:
        raise GatewayError("audit_unavailable", "export submission failed") from None


async def _lease(tx: Tx, ctx: JobContext) -> None:
    ctx.ensure_lease()
    valid = await tx.fetchval(
        """SELECT true FROM df.df_jobs WHERE id=$1 AND tenant_id=$2
        AND status='running' AND locked_by=$3 AND attempts=$4
        AND locked_until>clock_timestamp() FOR UPDATE""",
        ctx.job.id,
        ctx.job.tenant_id,
        ctx.job.locked_by,
        ctx.job.attempts,
    )
    if valid is not True:
        raise LeaseLost()


async def _principal(tx: Tx, tenant: UUID, user: UUID, session: UUID) -> Principal:
    row = await tx.fetchrow(
        """SELECT m.name,m.email,m.identity,t.name AS tenant_name,t.status,s.absolute_expires_at,
        (m.identity='owner' OR EXISTS(SELECT 1 FROM df.feature_grants f
           WHERE 'df.sql.use'=ANY(f.features) AND (f.role_key=m.identity OR
           f.role_key IN(SELECT role_key FROM df.org_member_roles WHERE user_id=m.id)))) AS feature
        FROM df.tenants t JOIN df.org_members m ON m.tenant_id=t.id
        JOIN df.web_sessions s ON s.tenant_id=t.id AND s.user_id=m.id
        WHERE t.id=$1 AND m.id=$2 AND s.id=$3 AND m.status='active'""",
        tenant,
        user,
        session,
    )
    if row is None:
        raise GatewayError("unauthorized", "session unavailable")
    p = Principal(
        tenant,
        row["tenant_name"],
        row["status"],
        session,
        user,
        row["name"],
        row["email"],
        row["identity"],
        frozenset(),
        frozenset({"df.sql.use"}) if row["feature"] else frozenset(),
        None,
        row["absolute_expires_at"],
    )
    await _active_session(tx, p, "sql", lock_session=True)
    return p


def _bounds(raw: str | None) -> tuple[int, int, int]:
    value = json.loads(raw) if raw else {}
    actual = value.get("export", {}) if isinstance(value, dict) else {}
    if not isinstance(actual, dict):
        raise GatewayError("policy_error", "invalid export bounds")
    result = []
    for name, bound in (("max_rows", MAX_ROWS), ("max_bytes", MAX_BYTES), ("timeout_seconds", 300)):
        item = actual.get(name, bound)
        if type(item) is not int or not 1 <= item <= bound:
            raise GatewayError("policy_error", "invalid export bounds")
        result.append(item)
    return result[0], result[1], result[2]


@dataclass(frozen=True)
class Prepared:
    p: Principal
    snapshot: Snapshot
    plan: Rewritten
    bindings: dict[str, MountedDataset]
    max_bytes: int
    timeout: int
    format: Literal["csv", "xlsx"] = "csv"
    generation: int | None = None


async def _prepare(
    tx: Tx,
    ctx: JobContext,
    root: Path,
    user: UUID,
    session: UUID,
    sql: str,
    format: Literal["csv", "xlsx"] = "csv",
    shared: QueryService | None = None,
) -> Prepared:
    tenant = ctx.job.tenant_id
    snapshot = await load_snapshot_tx(tx, tenant, user, "sql")
    p = await _principal(tx, tenant, user, session)
    generation = None
    if shared is None:
        entries, _, _ = await collect_file_entries(tx, tenant, snapshot, root)
        catalog = {key: value.entry for key, value in entries.items()}
    else:
        if shared.publisher is None:
            raise GatewayError("engine_unavailable", "embedded file publisher unavailable")
        await shared.publisher.refresh(tx, tenant, snapshot)
        mounted = shared.registry.snapshot(tenant)
        generation = mounted.generation
        catalog = await _current_catalog(tx, snapshot, mounted)
        entries = {key: mounted.entries[key] for key in catalog}

    max_rows, max_bytes, timeout = _bounds(
        await tx.fetchval("SELECT query_limits::text FROM df.tenant_settings")
    )
    plan = rewrite(
        sql,
        catalog,
        snapshot.principal,
        snapshot.grants,
        ctx.clock.now(),
        purpose="export",
        max_rows=max_rows,
    )
    return Prepared(p, snapshot, plan, entries, max_bytes, timeout, format, generation)


async def _owned_call(
    ctx: JobContext,
    root: Path,
    call: Callable[[threading.Event], Artifact],
) -> Artifact:
    signal = threading.Event()
    native = asyncio.create_task(asyncio.to_thread(call, signal))

    async def monitor() -> None:
        await ctx.lease_lost.wait()
        signal.set()

    watcher = asyncio.create_task(monitor())
    try:
        return await asyncio.shield(native)
    except asyncio.CancelledError:
        signal.set()
        # Executor must not release the worker slot before native cleanup.
        while not native.done():
            try:
                await asyncio.shield(native)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not native.cancelled() and native.exception() is None:
            await await_owned_thread(discard_artifact, root, ctx.job.tenant_id, native.result())
        raise
    finally:
        # This watcher only waits on an asyncio.Event. No await here: a late
        # cancellation after native success must not lose the owned artifact
        # between return and caller cleanup.
        watcher.cancel()


async def _run_owned(
    ctx: JobContext, config: WorkerSnapshotSettings, prepared: Prepared
) -> Artifact:
    spec = config.task(ctx.job.tenant_id, ctx.job.id)
    bindings = tuple(
        binding
        for key in prepared.plan.datasets
        if (binding := prepared.bindings[key].file) is not None
    )

    def call(signal: threading.Event) -> Artifact:
        return stream_worker_csv(
            spec,
            ctx.job.tenant_id,
            prepared.plan,
            files=bindings,
            cancel=signal,
            timeout_s=prepared.timeout,
            max_bytes=prepared.max_bytes,
            format=prepared.format,
        )

    return await _owned_call(ctx, spec.data_dir, call)


async def _run_embedded_owned(
    ctx: JobContext, shared: QueryService, prepared: Prepared
) -> Artifact:
    runtime = shared.registry.runtime
    if prepared.generation is None:
        raise GatewayError("engine_unavailable", "embedded generation unavailable")
    generation = prepared.generation
    bindings = tuple(
        binding
        for key in prepared.plan.datasets
        if (binding := prepared.bindings[key].file) is not None
    )

    def call(signal: threading.Event) -> Artifact:
        return stream_embedded_export(
            runtime,
            ctx.job.tenant_id,
            generation,
            prepared.plan,
            files=bindings,
            cancel=signal,
            timeout_s=prepared.timeout,
            max_bytes=prepared.max_bytes,
            format=prepared.format,
        )

    return await _owned_call(ctx, runtime.data_dir, call)


def register_export(registry: Registry, config: WorkerSnapshotSettings) -> None:
    """Register streaming in the actual bounded dedicated worker runtime."""

    async def run(ctx: JobContext, prepared: Prepared) -> Artifact:
        return await _run_owned(ctx, config, prepared)

    _register(registry, config.data_dir, run)


def register_embedded_export(registry: Registry, shared: QueryService) -> None:
    """Register only against existing server QueryService/InstanceCache."""
    if shared.publisher is None:
        raise GatewayError("engine_unavailable", "embedded export publisher unavailable")

    async def run(ctx: JobContext, prepared: Prepared) -> Artifact:
        return await _run_embedded_owned(ctx, shared, prepared)

    _register(registry, shared.registry.runtime.data_dir, run, shared=shared)


def _register(
    registry: Registry,
    root: Path,
    run: Callable[[JobContext, Prepared], Awaitable[Artifact]],
    *,
    shared: QueryService | None = None,
) -> None:
    async def handler(ctx: JobContext) -> dict[str, Any]:
        eid = ctx.job.target_id
        if not isinstance(eid, UUID):
            raise JobFailed("invalid_export_job")
        start = time.monotonic()
        artifact: Artifact | None = None
        access: AccessRecord | None = None
        try:
            async with ctx.tenant() as tx:
                await _lease(tx, ctx)
                row = await tx.fetchrow(
                    """SELECT requested_by,spec::text,request_id,status,format FROM df.exports
                    WHERE tenant_id=$1 AND id=$2 AND job_id=$3
                    AND kind='query' AND format IN ('csv','xlsx')
                    AND file_path IS NULL FOR UPDATE""",
                    ctx.job.tenant_id,
                    eid,
                    ctx.job.id,
                )
                if row is None or row["status"] not in ("queued", "running"):
                    raise JobNotNeeded("export_unavailable")
                raw = json.loads(row["spec"])
                user, sql = row["requested_by"], raw["sql"]
                format = row["format"]
                if format not in ("csv", "xlsx"):
                    raise JobFailed("invalid_export_job")
                session = UUID(raw["session_id"])
                request_id = row["request_id"]
                if not isinstance(request_id, UUID) or not isinstance(sql, str):
                    raise JobFailed("invalid_export_job")
                access = AccessRecord(
                    ctx.job.tenant_id,
                    user,
                    "",
                    request_id,
                    eid,
                    ctx.clock.now(),
                    0,
                    sql,
                    purpose="export",
                    export_id=eid,
                )
                prepared = await _prepare(tx, ctx, root, user, session, sql, format, shared)
                catalog = {key: value.entry for key, value in prepared.bindings.items()}
                datasets, columns, grants, filters, _ = _details(
                    prepared.plan, catalog, prepared.snapshot, ctx.clock.now(), purpose="export"
                )
                access = replace(
                    access,
                    principal_name=prepared.p.name,
                    datasets=datasets,
                    columns=columns,
                    grants=grants,
                    row_filters=filters,
                    rewritten_hash=sql_hash(prepared.plan.sql),
                    policy_version=prepared.snapshot.principal.policy_version,
                    authz_version=prepared.snapshot.principal.authz_version,
                )
                await tx.execute("UPDATE df.exports SET status='running' WHERE id=$1", eid)
            artifact = await run(ctx, prepared)
            async with ctx.tenant() as tx:
                await _lease(tx, ctx)
                still = await tx.fetchrow(
                    """SELECT requested_by,spec::text,request_id,status,format FROM df.exports
                    WHERE tenant_id=$1 AND id=$2 AND job_id=$3 AND kind='query'
                    AND format IN ('csv','xlsx') AND file_path IS NULL FOR UPDATE""",
                    ctx.job.tenant_id,
                    eid,
                    ctx.job.id,
                )
                if (
                    still is None
                    or still["status"] != "running"
                    or any(
                        still[key] != row[key]
                        for key in ("requested_by", "spec", "request_id", "format")
                    )
                ):
                    raise GatewayError("permission_denied", "export authorization changed")
                current = await _prepare(tx, ctx, root, user, session, sql, format, shared)
                if (
                    current.snapshot.principal.policy_version
                    != prepared.snapshot.principal.policy_version
                    or current.snapshot.principal.authz_version
                    != prepared.snapshot.principal.authz_version
                    or current.generation != prepared.generation
                    or current.plan != prepared.plan
                    or any(
                        current.bindings.get(k) != prepared.bindings[k]
                        for k in prepared.plan.datasets
                    )
                    or current.max_bytes != prepared.max_bytes
                    or current.timeout != prepared.timeout
                ):
                    raise GatewayError("permission_denied", "export authorization changed")
                await append_access(
                    tx,
                    replace(
                        access,
                        status="ok",
                        rows=artifact.rows,
                        bytes=artifact.bytes,
                        truncated_by=artifact.truncated_by,
                        duration_ms=int((time.monotonic() - start) * 1000),
                    ),
                )
                await tx.execute(
                    """UPDATE df.exports SET status='succeeded',row_count=$2,byte_size=$3,
                    file_path=$4,file_sha256=$5,truncated=$6,finished_at=clock_timestamp(),
                    spec=spec || $7::jsonb WHERE id=$1""",
                    eid,
                    artifact.rows,
                    artifact.bytes,
                    artifact.relative,
                    artifact.sha256,
                    artifact.truncated,
                    json.dumps(
                        {
                            "policy_version": access.policy_version,
                            "authz_version": access.authz_version,
                        }
                    ),
                )
            return {"export_id": str(eid), "rows": artifact.rows, "bytes": artifact.bytes}
        except BaseException as exc:
            if artifact is not None:
                await await_owned_thread(discard_artifact, root, ctx.job.tenant_id, artifact)
            if isinstance(
                exc,
                (LeaseLost, JobNotNeeded, asyncio.CancelledError, KeyboardInterrupt, SystemExit),
            ):
                raise
            if not isinstance(exc, Exception):
                raise
            code = _error_code(exc)
            try:
                async with ctx.tenant() as tx:
                    await _lease(tx, ctx)
                    if access is not None:
                        await append_access(
                            tx,
                            replace(
                                access,
                                status=_status(code),
                                error_code=code,
                                duration_ms=int((time.monotonic() - start) * 1000),
                            ),
                        )
                    await tx.execute(
                        """UPDATE df.exports SET status='failed',error_code=$2,
                        finished_at=clock_timestamp() WHERE id=$1 AND job_id=$3""",
                        eid,
                        code,
                        ctx.job.id,
                    )
            except LeaseLost:
                raise
            except Exception:
                raise JobFailed("audit_unavailable") from None
            raise JobFailed(code) from None

    async def followup(tx: Tx, ctx: JobContext, status: str) -> None:
        if status == "failed":
            await tx.execute(
                """UPDATE df.exports SET status='failed',error_code='internal_error',
                finished_at=clock_timestamp() WHERE id=$1 AND job_id=$2
                AND status IN ('queued','running')""",
                ctx.job.target_id,
                ctx.job.id,
            )

    registry.register("export_run", handler, timeout=timedelta(seconds=330), followup=followup)
