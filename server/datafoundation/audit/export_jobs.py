"""Bounded audit-list artifacts in an independently claimable leased audit_export_run."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from datafoundation.audit.oplog import Actor, record
from datafoundation.engine.worker import await_owned_thread
from datafoundation.gateway.exports.files import Artifact, discard_artifact, write_csv
from datafoundation.gateway.exports.xlsx import write_xlsx
from datafoundation.gateway.rewrite import GatewayError
from datafoundation.jobs.errors import JobFailed, JobNotNeeded, LeaseLost
from datafoundation.jobs.queue import enqueue
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.logs import redact_text
from datafoundation.policy.decision import PolicyError
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Database, Row, Tx
from datafoundation.tenancy.principal import Principal

Filter = Annotated[str | None, Field(max_length=128)]


class Window(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    start: datetime = Field(alias="from")
    end: datetime = Field(alias="to")

    @model_validator(mode="after")
    def bounded(self) -> Window:
        if (
            self.start.utcoffset() is None
            or self.end.utcoffset() is None
            or self.end <= self.start
            or self.end - self.start > timedelta(days=31)
        ):
            raise ValueError("invalid audit time window")
        return self


class AccessFilters(Window):
    principal_kind: Filter = None
    principal_id: Filter = None
    channel: Filter = None
    origin: Filter = None
    dataset_id: UUID | None = None
    status: Filter = None
    error_code: Filter = None
    turn_id: UUID | None = None
    request_id: UUID | None = None


class OperationFilters(Window):
    actor_id: Filter = None
    action: Filter = None
    target: Filter = None
    outcome: Filter = None

    @model_validator(mode="after")
    def target_shape(self) -> OperationFilters:
        if self.target:
            kind, sep, ref = self.target.partition(":")
            if not sep or not kind or not ref:
                raise ValueError("invalid audit target")
        return self


class AccessExport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["access"]
    format: Literal["csv", "xlsx"]
    filters: AccessFilters


class OperationExport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["operations"]
    format: Literal["csv", "xlsx"]
    filters: OperationFilters


AuditExportRequest = Annotated[AccessExport | OperationExport, Field(discriminator="kind")]
AUDIT_KINDS = frozenset({"audit_access", "audit_operations"})


async def audit_scope(tx: Tx, tenant: UUID, user: UUID, session: UUID) -> tuple[int, int]:
    """Recheck the actual current audit feature, fresh member and exact session."""
    try:
        snap = await load_snapshot_tx(tx, tenant, user, "web")
    except PolicyError:
        raise GatewayError("permission_denied", "audit snapshot unavailable") from None
    # Follow the query download lock order: tenant snapshot then exact session.
    await tx.fetchval(
        "SELECT id FROM df.web_sessions WHERE tenant_id=$1 AND id=$2 FOR SHARE", tenant, session
    )
    allowed = await tx.fetchval(
        """SELECT EXISTS(SELECT 1 FROM df.tenants t
        JOIN df.org_members m ON m.tenant_id=t.id JOIN df.web_sessions s
        ON s.tenant_id=t.id AND s.user_id=m.id WHERE t.id=$1 AND m.id=$2 AND s.id=$3
        AND t.status='active' AND m.status='active' AND s.ended_at IS NULL
        AND s.idle_expires_at>clock_timestamp() AND s.absolute_expires_at>clock_timestamp()
        AND (m.identity='owner' OR EXISTS(SELECT 1 FROM df.feature_grants f
        WHERE 'df.audit.view'=ANY(f.features) AND (f.role_key=m.identity OR f.role_key IN
        (SELECT role_key FROM df.org_member_roles WHERE user_id=m.id)))))""",
        tenant,
        user,
        session,
    )
    if allowed is not True:
        raise GatewayError("permission_denied", "audit feature or session unavailable")
    return snap.principal.policy_version, snap.principal.authz_version


async def submit_audit_export(
    db: Database, p: Principal, body: AuditExportRequest, request_id: UUID
) -> UUID:
    if not p.has("df.audit.view"):
        raise GatewayError("permission_denied", "audit feature unavailable")
    eid = uuid4()
    kind = "audit_access" if body.kind == "access" else "audit_operations"
    try:
        async with db.in_tenant(p.tenant_id) as tx:
            policy, authz = await audit_scope(tx, p.tenant_id, p.user_id, p.session_id)
            spec = {
                "session_id": str(p.session_id),
                "policy_version": policy,
                "authz_version": authz,
                "filters": body.filters.model_dump(mode="json", by_alias=True),
            }
            job = await enqueue(
                tx,
                tenant_id=p.tenant_id,
                kind="audit_export_run",
                idempotency_key=f"export:{p.tenant_id}:{eid}",
                target_id=eid,
                requested_by=p.user_id,
                max_attempts=1,
            )
            if job is None:
                raise GatewayError("internal_error", "export job conflict")
            await tx.execute(
                """INSERT INTO df.exports(id,tenant_id,requested_by,kind,format,spec,
                job_id,request_id) VALUES($1,$2,$3,$4,$5,$6::jsonb,$7,$8)""",
                eid,
                p.tenant_id,
                p.user_id,
                kind,
                body.format,
                json.dumps(spec),
                job,
                request_id,
            )
            await record(
                tx,
                tenant_id=p.tenant_id,
                action="audit.export",
                actor=Actor("member", str(p.user_id), p.name),
                target_type="export",
                target_id=str(eid),
                detail={"kind": kind, "format": body.format},
                request_id=request_id,
            )
    except GatewayError:
        raise
    except Exception:
        raise GatewayError("audit_unavailable", "audit submission failed") from None
    return eid


# Copy the precise page filter expressions; the worker never selects SQL text,
# raw tools/parameters, or hidden columns. The access export is the list view.
_ACCESS = """tenant_id=$1 AND occurred_at >= $2 AND occurred_at < $3
 AND ($4::text IS NULL OR principal_kind=$4) AND ($5::text IS NULL OR principal_id=$5)
 AND ($6::text IS NULL OR channel=$6) AND ($7::text IS NULL OR origin=$7)
 AND ($8::text IS NULL OR datasets @> jsonb_build_array(jsonb_build_object('id',$8::text)))
 AND ($9::text IS NULL OR status=$9) AND ($10::text IS NULL OR error_code=$10)
 AND ($11::uuid IS NULL OR agent_turn_id=$11) AND ($12::uuid IS NULL OR request_id=$12)"""
_OP = """tenant_id=$1 AND occurred_at >= $2 AND occurred_at < $3
 AND ($4::text IS NULL OR actor_id=$4) AND ($5::text IS NULL OR action=$5)
 AND ($6::text IS NULL OR target_type=$6 AND target_id=$7)
 AND ($8::text IS NULL OR outcome=$8)"""
ACCESS_COLS = (
    "id",
    "occurred_at",
    "duration_ms",
    "channel",
    "origin",
    "purpose",
    "principal_kind",
    "principal_id",
    "principal_name",
    "datasets",
    "rows_returned",
    "truncated",
    "status",
    "error_code",
    "agent_turn_id",
    "request_id",
)
OP_COLS = (
    "id",
    "occurred_at",
    "actor_kind",
    "actor_id",
    "actor_name",
    "action",
    "target_type",
    "target_id",
    "target_name",
    "outcome",
    "request_id",
    "turn_id",
)


def _format_row(row: Row, columns: Sequence[str]) -> tuple[object, ...]:
    return tuple(
        redact_text(value)
        if isinstance(value := row[key], str)
        else str(value)
        if isinstance(value, (UUID, datetime))
        else value
        for key in columns
    )


async def _page(
    tx: Tx,
    tenant: UUID,
    f: AccessFilters | OperationFilters,
    sequence: int,
    at: datetime | None,
    id: UUID | None,
) -> list[Row]:
    # Limit at SQL projection: malformed or enormous stored JSON never enters
    # the worker memory. Every output dataset list contains only IDs/names.
    if isinstance(f, AccessFilters):
        return await tx.fetch(
            f"""SELECT id,occurred_at,duration_ms,channel,origin,purpose,
         principal_kind,left(principal_id,1000) AS principal_id,
         left(principal_name,1000) AS principal_name,
         (SELECT coalesce(jsonb_agg(jsonb_build_object('id',left(d->>'id',80),
          'name',left(d->>'name',200))), '[]')::text FROM (
          SELECT d FROM jsonb_array_elements(datasets) AS d LIMIT 100) AS bounded) AS datasets,
         rows_returned,truncated,status,left(error_code,128) AS error_code,agent_turn_id,request_id
         FROM df.access_log WHERE {_ACCESS} AND seq <= $13 AND
         ($14::timestamptz IS NULL OR (occurred_at,id)<($14,$15::uuid))
         ORDER BY occurred_at DESC,id DESC LIMIT 100""",  # noqa: S608
            tenant,
            f.start,
            f.end,
            f.principal_kind,
            f.principal_id,
            f.channel,
            f.origin,
            str(f.dataset_id) if f.dataset_id else None,
            f.status,
            f.error_code,
            f.turn_id,
            f.request_id,
            sequence,
            at,
            id,
        )
    kind, _, ref = (f.target or "").partition(":")
    return await tx.fetch(
        f"""SELECT id,occurred_at,actor_kind,left(actor_id,1000) AS actor_id,
         left(actor_name,1000) AS actor_name,action,target_type,left(target_id,1000) AS target_id,
         left(target_name,1000) AS target_name,outcome,request_id,turn_id
         FROM df.audit_log WHERE {_OP} AND seq <= $9 AND
         ($10::timestamptz IS NULL OR (occurred_at,id)<($10,$11::uuid))
         ORDER BY occurred_at DESC,id DESC LIMIT 100""",  # noqa: S608
        tenant,
        f.start,
        f.end,
        f.actor_id,
        f.action,
        kind or None,
        ref or None,
        f.outcome,
        sequence,
        at,
        id,
    )


async def run_audit_export(ctx: JobContext, root: Path) -> dict[str, Any]:
    # Local import avoids an import cycle; reuse the existing lease/ownership
    # and configured row/byte/timeout bounds, not an independent writer budget.
    from datafoundation.gateway.exports.jobs import _bounds, _lease, _owned_call

    eid = ctx.job.target_id
    if eid is None:
        raise JobFailed("invalid_export_job")
    artifact: Artifact | None = None
    row: Row | None = None
    try:
        async with ctx.tenant() as tx:
            await _lease(tx, ctx)
            row = await tx.fetchrow(
                """SELECT requested_by,spec::text AS spec,kind,format,status
               FROM df.exports WHERE tenant_id=$1 AND id=$2 AND job_id=$3
               AND kind IN ('audit_access','audit_operations') AND file_path IS NULL FOR UPDATE""",
                ctx.job.tenant_id,
                eid,
                ctx.job.id,
            )
            if row is None or row["status"] not in ("queued", "running"):
                raise JobNotNeeded("export_unavailable")
            spec = json.loads(row["spec"])
            user, session = row["requested_by"], UUID(spec["session_id"])
            expected = (spec["policy_version"], spec["authz_version"])
            if await audit_scope(tx, ctx.job.tenant_id, user, session) != expected:
                raise GatewayError("permission_denied", "audit scope changed")
            access = row["kind"] == "audit_access"
            filters: AccessFilters | OperationFilters = (
                AccessFilters if access else OperationFilters
            ).model_validate(spec["filters"])
            sequence = int(
                await tx.fetchval(
                    "SELECT coalesce(max(seq),0) FROM df.access_log WHERE tenant_id=$1"
                    if access
                    else "SELECT coalesce(max(seq),0) FROM df.audit_log WHERE tenant_id=$1",
                    ctx.job.tenant_id,
                )
            )
            max_rows, max_bytes, timeout = _bounds(
                await tx.fetchval("SELECT query_limits::text FROM df.tenant_settings")
            )
            await tx.execute("UPDATE df.exports SET status='running' WHERE id=$1", eid)
        loop = asyncio.get_running_loop()
        columns = ACCESS_COLS if access else OP_COLS

        async def next_page(at: datetime | None, id: UUID | None) -> list[Row]:
            ctx.ensure_lease()
            async with ctx.tenant() as tx:
                await _lease(tx, ctx)
                if await audit_scope(tx, ctx.job.tenant_id, user, session) != expected:
                    raise GatewayError("permission_denied", "audit scope changed")
                return await _page(tx, ctx.job.tenant_id, filters, sequence, at, id)

        def rows(signal: threading.Event) -> Iterator[Sequence[object]]:
            at: datetime | None = None
            id: UUID | None = None
            while True:
                if signal.is_set():
                    raise LeaseLost()
                page = asyncio.run_coroutine_threadsafe(next_page(at, id), loop).result()
                if not page:
                    return
                for item in page:
                    if signal.is_set():
                        raise LeaseLost()
                    yield _format_row(item, columns)
                at, id = page[-1]["occurred_at"], page[-1]["id"]

        def write(signal: threading.Event) -> Artifact:
            writer = write_xlsx if row and row["format"] == "xlsx" else write_csv
            return writer(
                root,
                ctx.job.tenant_id,
                columns,
                rows(signal),
                max_rows=max_rows,
                max_bytes=max_bytes,
            )

        async with asyncio.timeout(timeout):
            artifact = await _owned_call(ctx, root, write)
        async with ctx.tenant() as tx:
            await _lease(tx, ctx)
            if await audit_scope(tx, ctx.job.tenant_id, user, session) != expected:
                raise GatewayError("permission_denied", "audit scope changed")
            changed = await tx.fetchval(
                """UPDATE df.exports SET status='succeeded',row_count=$4,
              byte_size=$5,truncated=$6,file_path=$7,file_sha256=$8,finished_at=clock_timestamp()
              WHERE tenant_id=$1 AND id=$2 AND job_id=$3 AND status='running' AND file_path IS NULL
              AND requested_by=$9 AND kind=$10 AND format=$11 AND spec=$12::jsonb RETURNING id""",
                ctx.job.tenant_id,
                eid,
                ctx.job.id,
                artifact.rows,
                artifact.bytes,
                artifact.truncated,
                artifact.relative,
                artifact.sha256,
                user,
                row["kind"],
                row["format"],
                row["spec"],
            )
            if changed != eid:
                raise GatewayError("permission_denied", "audit export changed")
        result = {"row_count": artifact.rows, "truncated": artifact.truncated}
        artifact = None  # committed; retention owns the artifact
        return result
    except (LeaseLost, JobNotNeeded):
        raise
    except Exception as exc:
        code = exc.code if isinstance(exc, GatewayError) else "internal_error"
        async with ctx.tenant() as tx:
            await _lease(tx, ctx)
            await tx.execute(
                """UPDATE df.exports SET status='failed',error_code=$4,
              finished_at=clock_timestamp() WHERE tenant_id=$1 AND id=$2 AND job_id=$3
              AND status IN ('queued','running')
                AND kind IN ('audit_access','audit_operations')""",
                ctx.job.tenant_id,
                eid,
                ctx.job.id,
                code,
            )
        raise JobFailed(code) from None
    finally:
        if artifact is not None:
            await await_owned_thread(discard_artifact, root, ctx.job.tenant_id, artifact)


def register_audit_export(registry: Registry, root: Path) -> None:
    async def handler(ctx: JobContext) -> dict[str, Any]:
        if ctx.job.kind != "audit_export_run":
            raise JobFailed("invalid_export_job")
        return await run_audit_export(ctx, root)

    async def followup(tx: Tx, ctx: JobContext, status: str) -> None:
        if status == "failed":
            await tx.execute(
                """UPDATE df.exports SET status='failed',error_code='internal_error',
                finished_at=clock_timestamp() WHERE tenant_id=$1 AND id=$2 AND job_id=$3
                AND status IN ('queued','running')
                AND kind IN ('audit_access','audit_operations')""",
                ctx.job.tenant_id,
                ctx.job.target_id,
                ctx.job.id,
            )

    registry.register(
        "audit_export_run", handler, timeout=timedelta(seconds=330), followup=followup
    )
