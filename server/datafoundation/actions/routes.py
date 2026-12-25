"""12 §3.11 authenticated action pages, using the durable action service."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from datafoundation.api.error_codes import ERROR_STATUS
from datafoundation.api.errors import ApiError
from datafoundation.api.routes import LOGIN, RouteSpec, current_principal, page_route
from datafoundation.connect.http.spec import SpecFailure
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.service import _active
from datafoundation.store import Database
from datafoundation.tenancy.principal import Principal

from .backend import ProductionBackend
from .definitions import Definition, Definitions
from .params import ActionFailure
from .runs import Actions, Caller, Run

router = APIRouter(prefix="/api/v1")
_CREATE = RouteSpec(feature="df.action.manage", mutating=True)
_MANAGE = RouteSpec(feature="df.action.manage", resource=("action", "manage"), mutating=True)
_DISCOVER = RouteSpec(resource=("action", "discover"), mutating=False)
_CHANGE = RouteSpec(resource=("action", "write"), mutating=True)
_LOGIN_WRITE = RouteSpec(login_only=True, mutating=True)


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str
    name: str
    description: str
    source_id: UUID
    target: dict[str, Any]
    params_schema: dict[str, Any]
    confirm_template: str
    irreversible: StrictBool = True
    idempotency_key_template: str = ""
    max_affected_rows: StrictInt | None = None
    timeout_seconds: StrictInt = 10
    agent_enabled: StrictBool = False
    owner_id: UUID | None = None

    def definition(self, principal: Principal) -> Definition:
        if self.owner_id is not None and self.owner_id != principal.user_id:
            raise ActionFailure("permission_denied")
        return Definition(**self.model_dump(exclude={"owner_id", "enabled", "expected_version"}))


class Update(Body):
    enabled: StrictBool
    expected_version: StrictInt | None = Field(default=None, ge=1)


class PreviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    params: dict[str, Any]
    author_trial: StrictBool = False


class ExecuteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm_irreversible: StrictBool = False


class Member(BaseModel):
    id: UUID
    name: str


class Named(Member):
    key: str


class ActionOut(BaseModel):
    id: UUID
    key: str
    name: str
    description: str
    source: Named
    target: dict[str, Any]
    params_schema: dict[str, Any]
    confirm_template: str
    irreversible: bool
    idempotency_key_template: str
    max_affected_rows: int | None
    timeout_seconds: int
    agent_enabled: bool
    enabled: bool
    version: int
    owner: Member
    created_at: datetime
    updated_at: datetime
    warnings: list[str]
    my_actions: list[Literal["discover", "manage", "write"]]
    enable_ready: bool | None


class ActionsOut(BaseModel):
    items: list[ActionOut]
    total: int


class PreviewOut(BaseModel):
    action_run_id: UUID
    summary: str
    previewable: bool
    affected_rows: int | None
    irreversible: bool
    expires_at: datetime
    preview_rows: list[dict[str, Any]]
    preview_truncated: bool
    warnings: list[str]


class ActionRef(Named):
    version: int


class RunError(BaseModel):
    code: str
    message: str


class RunOut(BaseModel):
    id: UUID
    action: ActionRef
    channel: Literal["web", "agent"]
    requested_by: Member
    confirmed_by: Member | None
    external_ref: str | None
    params_masked: dict[str, Any]
    turn_id: UUID | None
    trial: bool
    status: str
    previewable: bool
    preview_affected_rows: int | None
    affected_rows: int | None
    http_status: int | None
    response_excerpt: str
    error: RunError | None
    created_at: datetime
    expires_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class RunsOut(BaseModel):
    items: list[RunOut]
    total: int


def _error(exc: ActionFailure | SourceConflict | SpecFailure) -> ApiError:
    code = str(exc) if isinstance(exc, SourceConflict) else exc.code
    return ApiError(code if code in ERROR_STATUS else "validation_failed")


def _services(request: Request) -> tuple[Principal, Definitions, Actions]:
    principal = current_principal(request)
    db = request.app.state.db
    settings = request.app.state.settings
    return (
        principal,
        Definitions(db),
        Actions(
            db,
            settings.master_key,
            ProductionBackend(db, settings),
            previous=settings.master_key_previous,
        ),
    )


def _caller(request: Request, principal: Principal, *, trial: bool = False) -> Caller:
    return Caller(
        principal.tenant_id,
        principal.user_id,
        "web",
        UUID(request.state.request_id),
        trial=trial,
        author_trial=trial,
    )


@page_route(router, "GET", "/actions", spec=LOGIN, response_model=ActionsOut)
async def list_actions(
    request: Request,
    source_id: UUID | None = None,
    enabled: bool | None = None,
    agent_enabled: bool | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    principal, definitions, _ = _services(request)
    try:
        items, total = await definitions.list(
            principal,
            source_id=source_id,
            enabled=enabled,
            agent_enabled=agent_enabled,
            limit=limit,
            offset=offset,
        )
        return {"items": items, "total": total}
    except ActionFailure as exc:
        raise _error(exc) from None


@page_route(router, "POST", "/actions", spec=_CREATE, status_code=201, response_model=ActionOut)
async def create_action(request: Request, body: Body) -> dict[str, Any]:
    principal, definitions, _ = _services(request)
    try:
        id = await definitions.create(principal, body.definition(principal))
        return await definitions.get(principal, id)
    except (ActionFailure, SourceConflict, SpecFailure) as exc:
        raise _error(exc) from None


@page_route(router, "GET", "/actions/{id}", spec=_DISCOVER, response_model=ActionOut)
async def get_action(request: Request, id: UUID) -> dict[str, Any]:
    principal, definitions, _ = _services(request)
    try:
        return await definitions.get(principal, id)
    except ActionFailure as exc:
        raise _error(exc) from None


@page_route(router, "PUT", "/actions/{id}", spec=_MANAGE, response_model=ActionOut)
async def update_action(request: Request, id: UUID, body: Update) -> dict[str, Any]:
    principal, definitions, _ = _services(request)
    try:
        old = await definitions.get(principal, id)
        await definitions.update(
            principal,
            id,
            body.definition(principal),
            body.expected_version if body.expected_version is not None else old["version"],
            enabled=body.enabled,
        )
        return await definitions.get(principal, id)
    except (ActionFailure, SourceConflict, SpecFailure) as exc:
        raise _error(exc) from None


@page_route(router, "DELETE", "/actions/{id}", spec=_MANAGE, status_code=204)
async def delete_action(request: Request, id: UUID) -> Response:
    principal, definitions, _ = _services(request)
    try:
        await definitions.delete(principal, id)
        return Response(status_code=204)
    except ActionFailure as exc:
        raise _error(exc) from None


@page_route(
    router,
    "POST",
    "/actions/{id}/preview",
    spec=_LOGIN_WRITE,
    status_code=201,
    response_model=PreviewOut,
)
async def preview_action(
    request: Request, response: Response, id: UUID, body: PreviewBody
) -> dict[str, Any]:
    principal, _, actions = _services(request)
    try:
        if body.author_trial:
            if not principal.has("df.action.manage"):
                raise ActionFailure("permission_denied")
            run = await actions.propose(_caller(request, principal, trial=True), id, body.params)
        else:
            try:
                run = await actions.propose(_caller(request, principal), id, body.params)
            except ActionFailure as exc:
                if not principal.has("df.action.manage") or exc.code not in (
                    "action_not_found",
                    "action_disabled",
                ):
                    raise
                run = await actions.propose(
                    _caller(request, principal, trial=True), id, body.params
                )
        if run.reused:
            response.status_code = 200
        return {
            "action_run_id": run.id,
            "summary": run.summary,
            "previewable": run.previewable,
            "affected_rows": run.affected,
            "irreversible": run.irreversible,
            "expires_at": run.expires_at,
            "preview_rows": run.rows,
            "preview_truncated": run.affected is not None and run.affected > len(run.rows),
            "warnings": [],
        }
    except ActionFailure as exc:
        raise _error(exc) from None


_RUN_FIELDS = """
SELECT r.id,r.action_id,r.action_key,r.action_version,a.name AS action_name,r.channel,
r.requested_by,m.name AS requested_name,r.confirmed_by,c.name AS confirmed_name,
r.external_ref,r.params_masked::text,r.turn_id,r.trial,r.status,r.previewable,
r.preview_affected_rows,r.affected_rows,r.http_status,r.response_excerpt,r.error_code,
r.error_message,r.created_at,r.expires_at,r.started_at,r.finished_at
FROM df.action_runs r LEFT JOIN df.actions a ON a.id=r.action_id
LEFT JOIN df.org_members m ON m.id=r.requested_by
LEFT JOIN df.org_members c ON c.id=r.confirmed_by
"""


def _run_dict(row: Any) -> dict[str, Any]:
    values = {
        "id": row["id"],
        "action": {
            "id": row["action_id"],
            "key": row["action_key"],
            "name": row["action_name"] or row["action_key"],
            "version": row["action_version"],
        },
        "requested_by": {"id": row["requested_by"], "name": row["requested_name"] or ""},
        "confirmed_by": {"id": row["confirmed_by"], "name": row["confirmed_name"] or ""}
        if row["confirmed_by"]
        else None,
        "params_masked": json.loads(row["params_masked"]),
        **{
            k: row[k]
            for k in (
                "channel",
                "external_ref",
                "turn_id",
                "trial",
                "status",
                "previewable",
                "preview_affected_rows",
                "affected_rows",
                "http_status",
                "response_excerpt",
                "created_at",
                "expires_at",
                "started_at",
                "finished_at",
            )
        },
    }
    # This is an ordinary ActionRun field, not an HTTP error response.
    return RunOut(
        **values,
        error=RunError(code=row["error_code"], message=row["error_message"])
        if row["error_code"]
        else None,
    ).model_dump()


async def _read_runs(
    db: Database,
    principal: Principal,
    *,
    id: UUID | None = None,
    action_id: UUID | None = None,
    status: str | None = None,
    channel: str | None = None,
    turn_id: UUID | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    if (
        not 1 <= limit <= 200
        or offset < 0
        or any(d is not None and d.tzinfo is None for d in (start, end))
    ):
        raise ActionFailure("validation_failed")
    async with db.in_tenant(principal.tenant_id) as tx:
        await _active(tx, principal)
        manager = principal.has("df.action.manage") and await tx.fetchval(
            """SELECT EXISTS(SELECT 1 FROM df.org_members m WHERE m.id=$1 AND m.status='active'
            AND (m.identity='owner' OR EXISTS(SELECT 1 FROM df.feature_grants f
            WHERE 'df.action.manage'=ANY(f.features) AND (f.role_key=m.identity OR f.role_key IN
            (SELECT role_key FROM df.org_member_roles WHERE user_id=m.id)))))""",
            principal.user_id,
        )
        where = """ WHERE ($1 OR r.requested_by=$2) AND ($3::uuid IS NULL OR r.id=$3)
          AND ($4::uuid IS NULL OR r.action_id=$4) AND ($5::text IS NULL OR r.status=$5)
          AND ($6::text IS NULL OR r.channel=$6) AND ($7::uuid IS NULL OR r.turn_id=$7)
          AND ($8::timestamptz IS NULL OR r.created_at >= $8)
          AND ($9::timestamptz IS NULL OR r.created_at <= $9)"""
        args = (manager, principal.user_id, id, action_id, status, channel, turn_id, start, end)
        # Both fragments are fixed module literals; all values use positional binds.
        total = await tx.fetchval("SELECT count(*) FROM df.action_runs r" + where, *args)  # noqa: S608
        rows = await tx.fetch(
            _RUN_FIELDS + where + " ORDER BY r.created_at DESC,r.id LIMIT $10 OFFSET $11",
            *args,
            limit,
            offset,
        )
        return [_run_dict(row) for row in rows], int(total)


async def _detail(request: Request, principal: Principal, id: UUID) -> dict[str, Any]:
    rows, _ = await _read_runs(request.app.state.db, principal, id=id)
    if not rows:
        raise ActionFailure("action_run_not_found")
    return rows[0]


def _run_error(run: Run) -> None:
    if run.status in ("rejected", "expired", "failed", "unknown", "canceled"):
        code = (
            run.code
            or {
                "rejected": "permission_denied",
                "expired": "action_preview_expired",
                "failed": "action_execution_failed",
                "unknown": "action_outcome_unknown",
                "canceled": "preview_closed",
            }[run.status]
        )
        raise ActionFailure(code)


@page_route(router, "POST", "/action-runs/{id}/execute", spec=_CHANGE, response_model=RunOut)
async def execute_action(request: Request, id: UUID, body: ExecuteBody) -> dict[str, Any]:
    principal, _, actions = _services(request)
    try:
        await _detail(request, principal, id)
        run = await actions.confirm(
            _caller(request, principal), id, confirm_irreversible=body.confirm_irreversible
        )
        try:
            async with asyncio.timeout(8):
                while run.status == "running":
                    await asyncio.sleep(0.25)
                    run = await actions.status(principal.tenant_id, id)
        except TimeoutError:
            pass
        _run_error(run)
        return await _detail(request, principal, id)
    except (ActionFailure, SourceConflict) as exc:
        raise _error(exc) from None


@page_route(router, "POST", "/action-runs/{id}/cancel", spec=_LOGIN_WRITE, response_model=RunOut)
async def cancel_action(request: Request, id: UUID) -> dict[str, Any]:
    principal, _, actions = _services(request)
    try:
        before = await _detail(request, principal, id)
        if before["status"] != "pending_confirmation":
            raise ActionFailure("preview_closed")
        await actions.cancel(_caller(request, principal), id)
        return await _detail(request, principal, id)
    except (ActionFailure, SourceConflict) as exc:
        raise _error(exc) from None


@page_route(router, "GET", "/action-runs/{id}", spec=LOGIN, response_model=RunOut)
async def get_run(request: Request, id: UUID) -> dict[str, Any]:
    try:
        return await _detail(request, current_principal(request), id)
    except (ActionFailure, SourceConflict) as exc:
        raise _error(exc) from None


@page_route(router, "GET", "/action-runs", spec=LOGIN, response_model=RunsOut)
async def list_runs(
    request: Request,
    action_id: UUID | None = None,
    status: str | None = None,
    channel: Literal["web", "agent"] | None = None,
    turn_id: UUID | None = None,
    start: Annotated[datetime | None, Query(alias="from")] = None,
    end: Annotated[datetime | None, Query(alias="to")] = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    try:
        items, total = await _read_runs(
            request.app.state.db,
            current_principal(request),
            action_id=action_id,
            status=status,
            channel=channel,
            turn_id=turn_id,
            start=start,
            end=end,
            limit=limit,
            offset=offset,
        )
        return {"items": items, "total": total}
    except (ActionFailure, SourceConflict) as exc:
        raise _error(exc) from None
