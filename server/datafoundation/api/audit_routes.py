"""Tenant-scoped read-only audit endpoints (12 §3.18, 07 §26, 15 T-21)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel

from datafoundation.api.errors import ApiError
from datafoundation.api.routes import API_PREFIX, LOGIN, RouteSpec, current_principal, page_route
from datafoundation.audit.export_jobs import AuditExportRequest, submit_audit_export
from datafoundation.gateway.access import audit_sql
from datafoundation.gateway.exports.routes import ExportResponse, _fetch, _root, _worker
from datafoundation.gateway.rewrite import GatewayError
from datafoundation.logs import redact_text
from datafoundation.policy.decision import PolicyError, decide, decide_resource
from datafoundation.policy.explain import dataset_for
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.policy.route_context import _db, _now
from datafoundation.store import Row, Tx

router = APIRouter(prefix=API_PREFIX)
_AUDIT = RouteSpec(feature="df.audit.view", mutating=False)
Limit = Annotated[int, Query(ge=1, le=200)]
Offset = Annotated[int, Query(ge=0, le=100_000)]
Filter = Annotated[str | None, Query(max_length=128)]


class ActorView(BaseModel):
    kind: str
    id: str
    name: str


class TargetView(BaseModel):
    type: str
    id: str
    name: str


class AccessLogEntry(BaseModel):
    id: UUID
    occurred_at: datetime
    duration_ms: int
    channel: str
    origin: str
    purpose: str
    principal: ActorView
    datasets: list[dict[str, str]]
    rows_returned: int
    truncated: bool
    status: str
    error_code: str
    agent_turn_id: UUID | None
    request_id: UUID


class AccessDetail(AccessLogEntry):
    sql_text: str
    sql_hash: str
    rewritten_hash: str
    columns: list[dict[str, str]]
    grants: list[str]
    row_filters: list[dict[str, str]]
    inherit: list[dict[str, str | int]]
    result_refs: list[str]
    metrics: list[str]
    authz_version: int | None
    policy_version: int | None
    client_ip: str | None
    agent_tool: str
    agent_key: str
    agent_version: int | None
    agent_trial: bool | None
    cache_hit: bool


class AccessPage(BaseModel):
    items: list[AccessLogEntry]
    total: int


class OperationLogEntry(BaseModel):
    id: UUID
    occurred_at: datetime
    actor: ActorView
    action: str
    target: TargetView
    before: dict[str, str | int | bool | None] | None
    after: dict[str, str | int | bool | None] | None
    detail: dict[str, str | int | bool | None] | None
    outcome: str
    request_id: UUID | None
    turn_id: UUID | None


class OperationPage(BaseModel):
    items: list[OperationLogEntry]
    total: int


class IntegrityCheck(BaseModel):
    checked_at: datetime | None
    status: Literal["ok", "mismatch", "error", "unverified"]
    anchors_checked: int
    first_bad_anchor_id: UUID | None = None


class IntegrityView(BaseModel):
    last_anchor_at: datetime | None
    latest_check: IntegrityCheck | None


def _range(start: datetime, end: datetime) -> None:
    if (
        start.utcoffset() is None
        or end.utcoffset() is None
        or start >= end
        or end - start > timedelta(days=31)
    ):
        raise ApiError("bad_request")


def _decoded(raw: object) -> object:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return None
    return raw


def _text(raw: object) -> str:
    return redact_text(raw)[:1000] if isinstance(raw, str) else ""


def _strings(raw: object) -> list[str]:
    decoded = _decoded(raw)
    return (
        [_text(x) for x in decoded if isinstance(x, str)][:2000]
        if isinstance(decoded, list)
        else []
    )


def _objects(raw: object, keys: tuple[str, ...], *, columns: bool = False) -> list[dict[str, str]]:
    decoded = _decoded(raw)
    if not isinstance(decoded, list):
        return []
    result = []
    for x in decoded[:2000]:
        if not isinstance(x, dict):
            continue
        if columns and x.get("rule") not in {"visible", "mask"}:
            continue  # hidden column names never leave this endpoint
        result.append({k: _text(x[k]) for k in keys if isinstance(x.get(k), str)})
    return result


def _inherits(raw: object) -> list[dict[str, str | int]]:
    decoded = _decoded(raw)
    if not isinstance(decoded, list):
        return []
    result: list[dict[str, str | int]] = []
    for item in decoded[:2000]:
        if not isinstance(item, dict) or item.get("mode") not in {"unrestricted", "set"}:
            continue
        found: dict[str, str | int] = {k: _text(item.get(k)) for k in ("dataset", "object", "mode")}
        size = item.get("size")
        if type(size) is int and size >= 0:
            found["size"] = size
        result.append(found)
    return result


# Only read named contract fields. In particular tool_arguments, raw params,
# rewrite SQL and result rows are not selected, even in detail.
_ACCESS_FIELDS = """id, occurred_at, duration_ms, channel, origin, purpose,
    principal_kind,principal_id,principal_name,datasets,rows_returned,truncated,
    status,error_code,agent_turn_id,request_id"""
_ACCESS_WHERE = """tenant_id=$1 AND occurred_at >= $2 AND occurred_at < $3
    AND ($4::text IS NULL OR principal_kind=$4)
    AND ($5::text IS NULL OR principal_id=$5)
    AND ($6::text IS NULL OR channel=$6)
    AND ($7::text IS NULL OR origin=$7)
    AND ($8::text IS NULL OR datasets @> jsonb_build_array(jsonb_build_object('id',$8::text)))
    AND ($9::text IS NULL OR status=$9)
    AND ($10::text IS NULL OR error_code=$10)
    AND ($11::uuid IS NULL OR agent_turn_id=$11)
    AND ($12::uuid IS NULL OR request_id=$12)"""


def _access(row: Row) -> AccessLogEntry:
    return AccessLogEntry(
        id=row["id"],
        occurred_at=row["occurred_at"],
        duration_ms=row["duration_ms"],
        channel=row["channel"],
        origin=row["origin"],
        purpose=row["purpose"],
        principal=ActorView(
            kind=row["principal_kind"],
            id=_text(row["principal_id"]),
            name=_text(row["principal_name"]),
        ),
        datasets=_objects(row["datasets"], ("id", "name")),
        rows_returned=row["rows_returned"],
        truncated=row["truncated"],
        status=row["status"],
        error_code=_text(row["error_code"]),
        agent_turn_id=row["agent_turn_id"],
        request_id=row["request_id"],
    )


@page_route(router, "GET", "/audit/access", spec=_AUDIT)
async def access_list(
    request: Request,
    start: Annotated[datetime, Query(alias="from")],
    end: Annotated[datetime, Query(alias="to")],
    principal_kind: Filter = None,
    principal_id: Filter = None,
    channel: Filter = None,
    origin: Filter = None,
    dataset_id: UUID | None = None,
    status: Filter = None,
    error_code: Filter = None,
    turn_id: UUID | None = None,
    request_id: UUID | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> AccessPage:
    _range(start, end)
    p = current_principal(request)
    args = (
        p.tenant_id,
        start,
        end,
        principal_kind,
        principal_id,
        channel,
        origin,
        str(dataset_id) if dataset_id else None,
        status,
        error_code,
        turn_id,
        request_id,
    )
    async with _db(request).in_tenant(p.tenant_id) as tx:
        total = await tx.fetchval(
            f"SELECT count(*) FROM df.access_log WHERE {_ACCESS_WHERE}",  # noqa: S608
            *args,
        )
        rows = await tx.fetch(
            f"""SELECT {_ACCESS_FIELDS} FROM df.access_log WHERE {_ACCESS_WHERE}
            ORDER BY occurred_at DESC,id DESC LIMIT $13 OFFSET $14""",  # noqa: S608
            *args,
            limit,
            offset,
        )  # noqa: S608
    return AccessPage(items=[_access(row) for row in rows], total=int(total))


@page_route(router, "GET", "/audit/access/{id}", spec=_AUDIT)
async def access_detail(request: Request, id: UUID, at: datetime | None = None) -> AccessDetail:
    p = current_principal(request)
    if at is not None and at.utcoffset() is None:
        raise ApiError("bad_request")
    async with _db(request).in_tenant(p.tenant_id) as tx:
        rows = await tx.fetch(
            f"""SELECT {_ACCESS_FIELDS}, sql_text,sql_hash,rewritten_hash,
            columns,grants,row_filters,inherit,result_refs,metrics,authz_version,policy_version,
            host(client_ip) AS client_ip,agent_tool,agent_key,agent_version,agent_trial,cache_hit
            FROM df.access_log WHERE tenant_id=$1 AND id=$2
            AND ($3::timestamptz IS NULL OR occurred_at=$3)
            ORDER BY occurred_at DESC LIMIT 2""",  # noqa: S608
            p.tenant_id,
            id,
            at,
        )  # noqa: S608
    if len(rows) != 1:
        raise ApiError("not_found")
    row = rows[0]
    return AccessDetail(
        **_access(row).model_dump(),
        sql_text=audit_sql(row["sql_text"]),
        sql_hash=row["sql_hash"],
        rewritten_hash=row["rewritten_hash"],
        columns=_objects(row["columns"], ("dataset", "column", "rule"), columns=True),
        grants=_strings(row["grants"]),
        row_filters=_objects(row["row_filters"], ("dataset", "text")),
        inherit=_inherits(row["inherit"]),
        result_refs=_strings(row["result_refs"]),
        metrics=_strings(row["metrics"]),
        authz_version=row["authz_version"],
        policy_version=row["policy_version"],
        client_ip=row["client_ip"],
        agent_tool=_text(row["agent_tool"]),
        agent_key=_text(row["agent_key"]),
        agent_version=row["agent_version"],
        agent_trial=row["agent_trial"],
        cache_hit=row["cache_hit"],
    )


# Audit payloads are not a generic JSON dump. Only known scalar metadata
# survives. Structured params/conditions, arbitrary text, URL and secrets do not.
_SAFE_METADATA = frozenset(
    {
        "version",
        "status",
        "enabled",
        "active",
        "kind",
        "type",
        "id",
        "key",
        "label",
        "name",
        "count",
        "rows",
        "changed",
        "reason_code",
        "outcome",
        "sensitivity",
    }
)


def _metadata(raw: object) -> dict[str, str | int | bool | None] | None:
    data = _decoded(raw)
    if not isinstance(data, dict):
        return None
    result: dict[str, str | int | bool | None] = {}
    for key in _SAFE_METADATA:
        value = data.get(key)
        if key in data and (value is None or isinstance(value, (int, bool))):
            result[key] = value
        elif isinstance(value, str) and key in {
            "version",
            "status",
            "kind",
            "type",
            "id",
            "key",
            "reason_code",
            "outcome",
            "sensitivity",
        }:
            result[key] = _text(value)
    return result


async def _manage_target(request: Request, tx: Tx, kind: str, target: str) -> bool:
    p = current_principal(request)
    try:
        snapshot = await load_snapshot_tx(tx, p.tenant_id, p.user_id, "web")
        if kind == "dataset":
            ds = dataset_for(snapshot, target)
            return decide(snapshot.principal, ds, "manage", snapshot.grants, _now(request)).allowed
        if kind not in {"source", "action", "dashboard", "data_api"}:
            return False
        ref = UUID(target)
        table = {
            "source": "sources",
            "action": "actions",
            "dashboard": "dashboards",
            "data_api": "data_apis",
        }[kind]
        if not await tx.fetchval(
            f"SELECT EXISTS(SELECT 1 FROM df.{table} WHERE tenant_id=$1 AND id=$2)",  # noqa: S608
            p.tenant_id,
            ref,
        ):  # noqa: S608
            return False
        return decide_resource(
            snapshot.principal, kind, str(ref), "manage", snapshot.grants, _now(request)
        )
    except (PolicyError, ValueError):
        return False


_OP_WHERE = """tenant_id=$1 AND occurred_at >= $2 AND occurred_at < $3
    AND ($4::text IS NULL OR actor_id=$4) AND ($5::text IS NULL OR action=$5)
    AND ($6::text IS NULL OR target_type=$6 AND target_id=$7)
    AND ($8::text IS NULL OR outcome=$8)"""


@page_route(router, "GET", "/audit/operations", spec=LOGIN)
async def operation_list(
    request: Request,
    start: Annotated[datetime, Query(alias="from")],
    end: Annotated[datetime, Query(alias="to")],
    actor_id: Filter = None,
    action: Filter = None,
    target: Filter = None,
    outcome: Filter = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> OperationPage:
    _range(start, end)
    p = current_principal(request)
    full = p.has("df.audit.view")
    kind, sep, ref = (target or "").partition(":")
    if target and (not sep or not kind or not ref):
        raise ApiError("bad_request")
    async with _db(request).in_tenant(p.tenant_id) as tx:
        if not full and (not target or not await _manage_target(request, tx, kind, ref)):
            raise ApiError("permission_denied")
        args = (p.tenant_id, start, end, actor_id, action, kind or None, ref or None, outcome)
        count = await tx.fetchval(f"SELECT count(*) FROM df.audit_log WHERE {_OP_WHERE}", *args)  # noqa: S608
        rows = await tx.fetch(
            f"""SELECT id,occurred_at,actor_kind,actor_id,actor_name,action,
            target_type,target_id,target_name,before,after,detail,outcome,request_id,turn_id
            FROM df.audit_log WHERE {_OP_WHERE}
            ORDER BY occurred_at DESC,id DESC LIMIT $9 OFFSET $10""",  # noqa: S608
            *args,
            limit,
            offset,
        )  # noqa: S608
    return OperationPage(
        total=int(count),
        items=[
            OperationLogEntry(
                id=r["id"],
                occurred_at=r["occurred_at"],
                actor=ActorView(
                    kind=r["actor_kind"], id=_text(r["actor_id"]), name=_text(r["actor_name"])
                ),
                action=r["action"],
                target=TargetView(
                    type=r["target_type"], id=_text(r["target_id"]), name=_text(r["target_name"])
                ),
                before=_metadata(r["before"]) if full else None,
                after=_metadata(r["after"]) if full else None,
                detail=_metadata(r["detail"]) if full else None,
                outcome=r["outcome"],
                request_id=r["request_id"],
                turn_id=r["turn_id"],
            )
            for r in rows
        ],
    )


@page_route(router, "GET", "/audit/integrity", spec=_AUDIT)
async def integrity(request: Request) -> IntegrityView:
    p = current_principal(request)
    async with _db(request).in_tenant(p.tenant_id) as tx:
        at = await tx.fetchval(
            "SELECT max(anchored_at) FROM df.audit_anchors WHERE tenant_id=$1", p.tenant_id
        )
        rows = await tx.fetch(
            """SELECT DISTINCT ON (detail->>'log_kind') checked_at,status,
            anchors_checked,first_bad_anchor_id,
            detail->>'log_kind' AS kind FROM df.audit_integrity_checks WHERE tenant_id=$1
            AND detail->>'log_kind' IN ('access','operation')
            ORDER BY detail->>'log_kind',checked_at DESC,id DESC""",
            p.tenant_id,
        )
    if not rows:
        return IntegrityView(last_anchor_at=at, latest_check=None)
    bad = next((r for r in rows if r["status"] == "mismatch"), None)
    error = next((r for r in rows if r["status"] == "error"), None)
    status: Literal["ok", "mismatch", "error", "unverified"] = (
        "mismatch"
        if bad
        else "error"
        if error
        else "ok"
        if len(rows) == 2 and all(int(r["anchors_checked"]) > 0 for r in rows)
        else "unverified"
    )
    return IntegrityView(
        last_anchor_at=at,
        latest_check=IntegrityCheck(
            checked_at=min(r["checked_at"] for r in rows),
            status=status,
            anchors_checked=sum(int(r["anchors_checked"]) for r in rows),
            first_bad_anchor_id=bad["first_bad_anchor_id"] if bad else None,
        ),
    )


@page_route(
    router,
    "POST",
    "/audit/exports",
    spec=RouteSpec(feature="df.audit.view", mutating=True),
    response_model=ExportResponse,
    status_code=202,
)
async def export_audit(request: Request, body: AuditExportRequest) -> dict[str, Any]:
    await _worker(request, audit=True)
    _root(request)  # Existing proven artifact/download root must be available.
    try:
        eid = await submit_audit_export(
            _db(request), current_principal(request), body, UUID(request.state.request_id)
        )
    except GatewayError as exc:
        raise ApiError(exc.code) from None
    except PolicyError:
        raise ApiError("permission_denied") from None
    return await _fetch(request, eid)
