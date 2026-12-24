"""Permission-explain and self-permission page endpoints (07 §13)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Query, Request

from datafoundation.api.errors import ApiError
from datafoundation.api.routes import LOGIN, RouteSpec, current_principal, page_route
from datafoundation.audit.oplog import Actor, record
from datafoundation.policy.decision import PolicyError, VisibleSet
from datafoundation.policy.explain import dataset_for, decide_with_visibility, explain_result
from datafoundation.policy.repository import load_app_snapshot, load_snapshot
from datafoundation.policy.route_context import (
    Body,
    _as_list,
    _db,
    _error,
    _now,
    _provider,
    _snapshot,
)

_AUDIT = RouteSpec(feature="df.audit.view", mutating=True)
_SELF = RouteSpec(login_only=True, mutating=True)


class SubjectInput(Body):
    type: str
    id: UUID


class ResourceInput(Body):
    type: str
    id: UUID | None = None
    name: str | None = None


class ExplainInput(Body):
    subject: SubjectInput
    resource: ResourceInput
    action: str = "query"
    channel: str = "web"
    at: datetime | None = None


class SelfExplainInput(Body):
    dataset: str
    channel: str = "web"


async def policy_explain(request: Request, body: ExplainInput) -> Mapping[str, object]:
    actor = current_principal(request)
    if body.resource.type != "dataset":
        raise ApiError("resource_not_found")
    at = body.at or _now(request)
    if at.tzinfo is None:
        raise ApiError("validation_failed")
    try:
        if body.subject.type == "member":
            snap = await load_snapshot(_db(request), actor.tenant_id, body.subject.id, body.channel)
        elif body.subject.type == "app":
            snap = await load_app_snapshot(_db(request), actor.tenant_id, body.subject.id)
        else:
            raise ApiError("subject_not_found")
        ref = str(body.resource.id) if body.resource.id else body.resource.name or ""
        ds = dataset_for(snap, ref)
        decision = await decide_with_visibility(snap, ds, body.action, at, _provider(request))
        result = explain_result(snap, ds, decision, privileged=True)
    except PolicyError as exc:
        if str(exc) == "dataset_not_found":
            raise ApiError("resource_not_found") from None
        raise _error(exc) from None
    async with _db(request).in_tenant(actor.tenant_id) as tx:
        await record(
            tx,
            tenant_id=actor.tenant_id,
            action="policy.explain",
            actor=Actor("member", str(actor.user_id)),
            target_type=body.subject.type,
            target_id=str(body.subject.id),
            detail={"dataset": str(ds.id)},
        )
    return result


async def self_explain(request: Request, body: SelfExplainInput) -> Mapping[str, object]:
    snap = await _snapshot(request, body.channel)
    try:
        ds = dataset_for(snap, body.dataset)
        decision = await decide_with_visibility(
            snap, ds, "query", _now(request), _provider(request)
        )
        if not decision.allowed:
            raise ApiError("dataset_not_found")
        return explain_result(snap, ds, decision, privileged=False)
    except PolicyError as exc:
        raise _error(exc) from None


async def self_permissions(
    request: Request,
    q: str = "",
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> dict[str, object]:
    p = current_principal(request)
    snap = await _snapshot(request)
    items = []
    memo: dict[tuple[str, str], VisibleSet] = {}
    try:
        for ds in snap.datasets:
            full = f"{ds.space}.{ds.name}"
            if q.lower() not in full.lower():
                continue
            decision = await decide_with_visibility(
                snap, ds, "discover", _now(request), _provider(request), memo
            )
            if not decision.allowed:
                continue
            actions = []
            for action in ("discover", "query", "export", "write", "manage"):
                result = await decide_with_visibility(
                    snap, ds, action, _now(request), _provider(request), memo
                )
                if result.allowed:
                    actions.append(action)
            items.append({"id": ds.id, "full_name": full, "label": "", "actions": actions})
    except PolicyError as exc:
        raise _error(exc) from None
    return {
        "features": sorted(p.features),
        "attributes": [
            {"key": k, "label": k, "values": _as_list(v)} for k, v in snap.principal.attrs.items()
        ],
        "datasets": {"items": items[offset : offset + limit], "total": len(items)},
    }


def register_permission_routes(router: APIRouter) -> None:
    """Keep the original page registration order and operation names."""
    page_route(router, "POST", "/policy/explain", spec=_AUDIT)(policy_explain)
    page_route(router, "POST", "/me/permissions/explain", spec=_SELF)(self_explain)
    page_route(router, "GET", "/me/permissions", spec=LOGIN)(self_permissions)
