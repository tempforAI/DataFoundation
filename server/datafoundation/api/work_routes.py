"""Current-member jobs and notifications, with strictly projected tenant data."""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from datafoundation.api.error_codes import ERROR_STATUS
from datafoundation.api.errors import ApiError
from datafoundation.api.routes import API_PREFIX, LOGIN, RouteSpec, current_principal, page_route
from datafoundation.audit.oplog import Actor, record
from datafoundation.jobs.queue import cancel
from datafoundation.logs import redact_text
from datafoundation.policy.decision import PolicyError, decide, decide_resource
from datafoundation.policy.explain import dataset_for
from datafoundation.policy.repository import Snapshot, load_snapshot_tx
from datafoundation.policy.route_context import _db, _now
from datafoundation.store import Row, Tx
from datafoundation.tenancy.principal import Principal

router = APIRouter(prefix=API_PREFIX)
_WRITE = RouteSpec(login_only=True, mutating=True)
Limit = Annotated[int, Query(ge=1, le=200)]
Offset = Annotated[int, Query(ge=0, le=100_000)]
Filter = Annotated[str | None, Query(max_length=64)]
_JOB_LABELS: dict[str, tuple[str, str]] = {
    "sync_run": ("同步", "sync"),
    "model_run": ("建模", "model"),
    "quality_check": ("质量检查", "quality_rule"),
    "ontology_mirror": ("本体镜像", "dataset"),
    "lake_maintenance": ("湖仓维护", ""),
    "sync_key_scan": ("同步键扫描", "sync"),
    "master_sync": ("主数据同步", "master_sync"),
    "source_discovery": ("数据源发现", "source"),
    "source_health": ("源健康检查", "source"),
    "file_ingest": ("文件解析或落地", "file_version"),
    "file_snapshot_migrate": ("文件快照迁移", "dataset"),
    "action_expire": ("动作预演过期", "action_run"),
    "action_execute": ("动作执行", "action_run"),
    "credential_rewrap": ("凭证维护", ""),
    "export_run": ("查询导出", "export"),
    "audit_export_run": ("审计导出", "export"),
    "ai_catalog": ("智能编目", "dataset"),
    "ai_api_spec": ("接口识别", "ai_draft"),
    "ai_quality_suggest": ("质量建议", "ai_draft"),
    "ai_embed": ("语义索引", ""),
    "subscription_send": ("订阅投递", "subscription"),
    "audit_anchor": ("审计锚定", ""),
    "audit_verify": ("审计校验", ""),
    "retention_cleanup": ("保留清理", ""),
}
_EXPORT_KINDS = frozenset({"export_run", "audit_export_run"})
_ADMIN_FEATURES = frozenset({"df.pipeline.manage", "df.settings.manage"})


class Target(BaseModel):
    type: str
    id: UUID | None


class Progress(BaseModel):
    done: int
    total: int
    unit: str


class JobView(BaseModel):
    id: UUID
    kind: str
    kind_label: str
    target: Target
    status: Literal["pending", "running", "done", "failed", "canceled"]
    attempts: int
    max_attempts: int
    run_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    progress: Progress | None
    result: None = None
    last_error: str
    requested_by: UUID | None
    cancelable: bool
    result_link: str | None
    export_id: UUID | None


class JobsPage(BaseModel):
    items: list[JobView]
    total: int


class NotificationRef(BaseModel):
    type: str
    id: str


class Notification(BaseModel):
    id: UUID
    kind: str
    title: str
    body: str
    link: str
    ref: NotificationRef
    read: bool
    created_at: datetime


class NotificationsPage(BaseModel):
    items: list[Notification]
    total: int
    unread_count: int


class ReadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: list[UUID] | None = Field(default=None, min_length=1, max_length=200)
    all: StrictBool | None = None

    @model_validator(mode="after")
    def one(self) -> ReadInput:
        if not (
            (self.model_fields_set == {"ids"} and self.ids is not None)
            or (self.model_fields_set == {"all"} and self.all is True)
        ):
            raise ValueError("select ids or all, not both")
        return self


def _progress(value: object) -> Progress | None:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict):
        return None
    done, total, unit = value.get("done"), value.get("total"), value.get("unit")
    if type(done) is not int or type(total) is not int or not 0 <= done <= total or total < 1:
        return None
    if unit not in ("rows", "files", "objects", "columns", "items", "batches", "bytes", "steps"):
        return None
    return Progress(done=done, total=total, unit=unit)


def _job_error(row: Row) -> str:
    if row["status"] == "done":
        return ""
    if row["status"] == "canceled":
        return "已取消（已执行的外部操作不会撤回）"
    raw = row["last_error"]
    if not raw:
        return ""
    # The queue log may contain upstream error strings. Only known public
    # codes or a neutral message leave this endpoint; never raw error detail.
    if raw in ERROR_STATUS:
        return str(raw)
    return "任务未成功完成，请查看有权限的目标对象或联系部署人员。"


async def _current_scope(tx: Tx, p: Principal) -> bool:
    # Current member/session from guard, then check actual current meta feature
    # within this same tenant transaction, not a client mine/user argument.
    if not await tx.fetchval(
        "SELECT id FROM df.tenants WHERE id=$1 AND status='active' FOR SHARE", p.tenant_id
    ):
        raise ApiError("tenant_suspended")
    await tx.fetchval(
        "SELECT id FROM df.web_sessions WHERE tenant_id=$1 AND id=$2 FOR SHARE",
        p.tenant_id,
        p.session_id,
    )
    allowed = await tx.fetchval(
        """SELECT EXISTS(SELECT 1 FROM df.tenants t
        JOIN df.org_members m ON m.tenant_id=t.id JOIN df.web_sessions s
          ON s.tenant_id=t.id AND s.user_id=m.id
        WHERE t.id=$1 AND m.id=$2 AND s.id=$3 AND t.status='active' AND m.status='active'
          AND s.ended_at IS NULL AND s.idle_expires_at>clock_timestamp()
          AND s.absolute_expires_at>clock_timestamp())""",
        p.tenant_id,
        p.user_id,
        p.session_id,
    )
    if not allowed:
        raise ApiError("unauthorized")
    if not p.features & _ADMIN_FEATURES:
        return False
    return bool(
        await tx.fetchval(
            """SELECT EXISTS(SELECT 1 FROM df.org_members m
        WHERE m.tenant_id=$1 AND m.id=$2 AND m.status='active' AND (m.identity='owner'
          OR EXISTS(SELECT 1 FROM df.feature_grants f WHERE f.tenant_id=$1
              AND f.features && ARRAY['df.pipeline.manage','df.settings.manage']::text[]
              AND (f.role_key=m.identity OR f.role_key IN
                  (SELECT role_key FROM df.org_member_roles WHERE user_id=m.id)))))""",
            p.tenant_id,
            p.user_id,
        )
    )


async def _snapshot(tx: Tx, p: Principal) -> Snapshot | None:
    try:
        return await load_snapshot_tx(tx, p.tenant_id, p.user_id, "web")
    except PolicyError:
        return None


async def _link(
    tx: Tx, p: Principal, snap: Snapshot | None, kind: str, id: UUID | None, now: datetime
) -> str:
    if id is None or snap is None:
        return ""
    try:
        if kind == "dataset" and p.has("df.catalog.view"):
            ds = dataset_for(snap, str(id))
            if decide(snap.principal, ds, "discover", snap.grants, now).allowed:
                return f"/app/datasets/{id}"
        if kind in {"source", "file_version"} and p.has("df.source.manage"):
            source = id
            if kind == "file_version":
                source = await tx.fetchval(
                    "SELECT source_id FROM df.file_versions WHERE tenant_id=$1 AND id=$2",
                    p.tenant_id,
                    id,
                )
            if not isinstance(source, UUID):
                return ""
            if await tx.fetchval(
                "SELECT EXISTS(SELECT 1 FROM df.sources WHERE tenant_id=$1 AND id=$2 "
                "AND lifecycle<>'deleted')",
                p.tenant_id,
                source,
            ) and decide_resource(
                snap.principal, "source", str(source), "discover", snap.grants, now
            ):
                return f"/app/sources/{id}" if kind == "source" else f"/app/file-versions/{id}"
    except PolicyError:
        return ""
    return ""


_JOB_FIELDS = """j.id,j.kind,j.target_id,j.status,j.attempts,j.max_attempts,j.run_at,
    j.started_at,j.finished_at,j.progress::text AS progress,j.last_error,j.requested_by,
    e.id AS export_id,e.requested_by AS export_requester,e.status AS export_status,
    (e.file_path IS NULL) AS no_artifact,d.id AS discovery_id,d.status AS discovery_status"""
_JOB_JOINS = """FROM df.df_jobs j LEFT JOIN df.exports e ON e.tenant_id=j.tenant_id
    AND e.job_id=j.id AND e.id=j.target_id AND ((j.kind='export_run' AND e.kind='query')
    OR (j.kind='audit_export_run' AND e.kind IN ('audit_access','audit_operations')))
    LEFT JOIN LATERAL (SELECT min(d0.id::text)::uuid AS id, 'running' AS status
        FROM df.source_discoveries d0 WHERE d0.tenant_id=j.tenant_id AND d0.job_id=j.id
        AND d0.source_id=j.target_id AND d0.status='running' AND j.kind='source_discovery'
        HAVING count(*)=1) d ON true"""
_JOB_WHERE = """j.tenant_id=$1 AND ($3::boolean OR j.requested_by=$2)
    AND ($4::text IS NULL OR j.kind=$4) AND ($5::text IS NULL OR j.status=$5)
    AND ($6::uuid IS NULL OR j.target_id=$6)
    AND ($7::timestamptz IS NULL OR j.created_at >= $7)
    AND ($8::timestamptz IS NULL OR j.created_at < $8)"""


def _cancelable(row: Row) -> bool:
    if row["kind"] in _EXPORT_KINDS:
        return (
            row["status"] in {"pending", "running"}
            and row["export_status"] in {"queued", "running"}
            and row["export_id"] is not None
            and row["no_artifact"] is True
        )
    if row["kind"] == "source_discovery":
        return row["status"] == "pending" and row["discovery_id"] is not None
    return bool(row["kind"] == "ai_catalog" and row["status"] == "pending")


async def _job_view(
    tx: Tx, row: Row, p: Principal, snap: Snapshot | None, now: datetime
) -> JobView:
    label, kind = _JOB_LABELS.get(row["kind"], ("其他任务", ""))
    target = row["target_id"] if kind else None
    link = await _link(tx, p, snap, kind, target, now)
    own_export = (
        row["export_id"]
        if row["kind"] in _EXPORT_KINDS and row["export_requester"] == p.user_id
        else None
    )
    return JobView(
        id=row["id"],
        kind=row["kind"] if row["kind"] in _JOB_LABELS else "unknown",
        kind_label=label,
        target=Target(type=kind, id=target),
        status=row["status"],
        attempts=row["attempts"],
        max_attempts=row["max_attempts"],
        run_at=row["run_at"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        progress=_progress(row["progress"]),
        last_error=_job_error(row),
        requested_by=row["requested_by"],
        cancelable=_cancelable(row),
        result_link=link or None,
        export_id=own_export,
    )


@page_route(router, "GET", "/jobs", spec=LOGIN)
async def jobs(
    request: Request,
    mine: bool = True,
    kind: Filter = None,
    status: Filter = None,
    target_id: UUID | None = None,
    start: Annotated[datetime | None, Query(alias="from")] = None,
    end: Annotated[datetime | None, Query(alias="to")] = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> JobsPage:
    if (
        any(value is not None and value.utcoffset() is None for value in (start, end))
        or start is not None
        and end is not None
        and start >= end
    ):
        raise ApiError("bad_request")
    p = current_principal(request)
    async with _db(request).in_tenant(p.tenant_id) as tx:
        admin = await _current_scope(tx, p)
        if not mine and not admin:
            raise ApiError("permission_denied")
        args = (p.tenant_id, p.user_id, not mine, kind, status, target_id, start, end)
        total = await tx.fetchval(f"SELECT count(*) FROM df.df_jobs j WHERE {_JOB_WHERE}", *args)  # noqa: S608
        rows = await tx.fetch(
            f"""SELECT {_JOB_FIELDS} {_JOB_JOINS} WHERE {_JOB_WHERE}
            ORDER BY j.created_at DESC,j.id DESC LIMIT $9 OFFSET $10""",
            *args,
            limit,
            offset,
        )  # noqa: S608
        snap = (
            await _snapshot(tx, p)
            if any(
                _JOB_LABELS.get(row["kind"], ("", ""))[1] in {"source", "dataset", "file_version"}
                for row in rows
            )
            else None
        )
        views = [await _job_view(tx, row, p, snap, _now(request)) for row in rows]
    return JobsPage(items=views, total=int(total))


async def _get_job(tx: Tx, p: Principal, id: UUID, admin: bool, *, lock: bool = False) -> Row:
    # The join is needed for truthful target/cancelability only; no payload/result.
    sql = f"""SELECT {_JOB_FIELDS} {_JOB_JOINS} WHERE j.tenant_id=$1 AND j.id=$2
         AND ($3::boolean OR j.requested_by=$4)"""  # noqa: S608
    row = await tx.fetchrow(
        sql + (" FOR UPDATE OF j" if lock else ""), p.tenant_id, id, admin, p.user_id
    )
    if row is None:
        raise ApiError("job_not_found")
    return row


@page_route(router, "GET", "/jobs/{id}", spec=LOGIN)
async def job_detail(request: Request, id: UUID) -> JobView:
    p = current_principal(request)
    async with _db(request).in_tenant(p.tenant_id) as tx:
        admin = await _current_scope(tx, p)
        row = await _get_job(tx, p, id, admin)
        return await _job_view(tx, row, p, await _snapshot(tx, p), _now(request))


@page_route(router, "POST", "/jobs/{id}/cancel", spec=_WRITE)
async def cancel_job(request: Request, id: UUID) -> JobView:
    p = current_principal(request)
    async with _db(request).in_tenant(p.tenant_id) as tx:
        admin = await _current_scope(tx, p)
        # Avoid locking unrelated running/terminal domain jobs merely to reject.
        first = await _get_job(tx, p, id, admin)
        if not _cancelable(first):
            raise ApiError("job_not_cancelable")
        row = await _get_job(tx, p, id, admin, lock=True)
        if not _cancelable(row):
            raise ApiError("job_not_cancelable")
        if row["kind"] in _EXPORT_KINDS:
            # This lock order matches the export handler's lease -> row order.
            result = await tx.fetchval(
                """UPDATE df.exports SET status='canceled',error_code='query_canceled',
                finished_at=clock_timestamp(),download_token_hash=NULL,download_expires_at=NULL
                WHERE tenant_id=$1 AND id=$2 AND job_id=$3 AND file_path IS NULL
                AND status IN ('queued','running') RETURNING id""",
                p.tenant_id,
                row["export_id"],
                id,
            )
            if result != row["export_id"]:
                raise ApiError("job_not_cancelable")
        elif row["kind"] == "source_discovery":
            # Only pending discovery: no source I/O has been claimed. Use the
            # existing discovery reconciliation category; never fabricate success.
            await tx.fetchval(
                "SELECT id FROM df.sources WHERE tenant_id=$1 AND id=$2 FOR UPDATE",
                p.tenant_id,
                row["target_id"],
            )
            changed = await tx.fetchval(
                """UPDATE df.source_discoveries SET status='failed',
                error_code='discovery_job_incomplete',error_message='',finished_at=clock_timestamp()
                WHERE tenant_id=$1 AND source_id=$2 AND id=$3 AND job_id=$4
                AND status='running' RETURNING id""",
                p.tenant_id,
                row["target_id"],
                row["discovery_id"],
                id,
            )
            if changed != row["discovery_id"]:
                raise ApiError("job_not_cancelable")
            await tx.execute(
                """UPDATE df.sources s SET discovery_status=CASE
                WHEN d.config_version=s.config_version THEN 'failed' ELSE 'stale' END,
                updated_at=clock_timestamp() FROM df.source_discoveries d
                WHERE s.tenant_id=$1 AND s.id=$2 AND s.lifecycle<>'deleted' AND d.id=$3
                AND d.job_id=$4 AND d.tenant_id=s.tenant_id AND d.source_id=s.id
                AND NOT EXISTS(SELECT 1 FROM df.source_discoveries newer WHERE
                  newer.tenant_id=s.tenant_id AND newer.source_id=s.id AND newer.seq>d.seq)""",
                p.tenant_id,
                row["target_id"],
                row["discovery_id"],
                id,
            )
        if not await cancel(tx, id):
            raise ApiError("job_not_cancelable")
        await record(
            tx,
            tenant_id=p.tenant_id,
            action="job.cancel",
            actor=Actor("member", str(p.user_id), p.name),
            target_type="job",
            target_id=str(id),
            detail={"kind": row["kind"]},
        )
        new = await _get_job(tx, p, id, admin)
        return await _job_view(tx, new, p, await _snapshot(tx, p), _now(request))


_NOTIFICATION_KINDS = frozenset(
    {
        "schema_drift",
        "quality_alert",
        "quality_recovered",
        "job_failed",
        "subscription",
        "export_ready",
        "system",
    }
)


_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|token|authorization|api_key)\s*[:=]\s*(?:bearer\s+)?(?:[\"'][^\"']*[\"']|[^\s,;]+)"
)


def _notification_text(value: str, limit: int) -> str:
    return _SECRET_ASSIGNMENT.sub(lambda m: m[1] + "=***", redact_text(value))[:limit]


async def _notification(
    tx: Tx, row: Row, p: Principal, snap: Snapshot | None, now: datetime
) -> Notification:
    kind = row["ref_type"]
    try:
        id = UUID(row["ref_id"])
    except (ValueError, TypeError):
        id = None
    link = await _link(tx, p, snap, kind, id, now)
    if kind in {"job", "export"} and id is not None:
        job = (
            await tx.fetchval(
                "SELECT id FROM df.df_jobs WHERE tenant_id=$1 AND requested_by=$2 AND id=$3",
                p.tenant_id,
                p.user_id,
                id,
            )
            if kind == "job"
            else await tx.fetchval(
                "SELECT job_id FROM df.exports WHERE tenant_id=$1 AND requested_by=$2 AND id=$3",
                p.tenant_id,
                p.user_id,
                id,
            )
        )
        if isinstance(job, UUID):
            link = f"/app/tasks?job={job}"
    # Never trust the stored arbitrary link. Canonical links are reconstructed
    # only from an actual, currently accessible reference and known routes.
    return Notification(
        id=row["id"],
        kind=row["kind"] if row["kind"] in _NOTIFICATION_KINDS else "system",
        title=_notification_text(row["title"], 100),
        body=_notification_text(row["body"], 2000),
        link=link,
        ref=NotificationRef(
            type=kind
            if link
            and id is not None
            and kind in {"source", "dataset", "file_version", "job", "export"}
            else "",
            id=str(id) if id and link else "",
        ),
        read=row["read_at"] is not None,
        created_at=row["created_at"],
    )


@page_route(router, "GET", "/notifications", spec=LOGIN)
async def notifications(
    request: Request, unread: bool = False, limit: Limit = 50, offset: Offset = 0
) -> NotificationsPage:
    p = current_principal(request)
    async with _db(request).in_tenant(p.tenant_id) as tx:
        await _current_scope(tx, p)
        total = await tx.fetchval(
            """SELECT count(*) FROM df.notifications WHERE tenant_id=$1 AND user_id=$2
        AND (NOT $3::boolean OR read_at IS NULL)""",
            p.tenant_id,
            p.user_id,
            unread,
        )
        count = await tx.fetchval(
            "SELECT count(*) FROM df.notifications WHERE tenant_id=$1 AND user_id=$2 "
            "AND read_at IS NULL",
            p.tenant_id,
            p.user_id,
        )
        rows = await tx.fetch(
            """SELECT id,kind,title,body,ref_type,ref_id,read_at,created_at
        FROM df.notifications WHERE tenant_id=$1 AND user_id=$2
        AND (NOT $3::boolean OR read_at IS NULL)
        ORDER BY created_at DESC,id DESC LIMIT $4 OFFSET $5""",
            p.tenant_id,
            p.user_id,
            unread,
            limit,
            offset,
        )
        snap = (
            await _snapshot(tx, p)
            if any(row["ref_type"] in {"source", "dataset", "file_version"} for row in rows)
            else None
        )
        items = [await _notification(tx, row, p, snap, _now(request)) for row in rows]
    return NotificationsPage(items=items, total=int(total), unread_count=int(count))


@page_route(router, "POST", "/notifications/read", spec=_WRITE, status_code=204)
async def mark_read(request: Request, body: ReadInput) -> Response:
    p = current_principal(request)
    async with _db(request).in_tenant(p.tenant_id) as tx:
        await _current_scope(tx, p)
        await tx.execute(
            """UPDATE df.notifications SET read_at=clock_timestamp()
            WHERE tenant_id=$1 AND user_id=$2 AND read_at IS NULL
            AND ($3::boolean OR id=ANY($4::uuid[]))""",
            p.tenant_id,
            p.user_id,
            body.all is True,
            body.ids or [],
        )
    return Response(status_code=204)
