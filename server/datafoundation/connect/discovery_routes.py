"""Authenticated manual discovery enqueue; no remote source I/O in HTTP."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import BaseModel

from datafoundation.api.error_codes import ERROR_STATUS
from datafoundation.api.errors import ApiError
from datafoundation.api.routes import API_PREFIX, RouteSpec, current_principal, page_route
from datafoundation.config import Settings
from datafoundation.connect.discovery_enqueue import DiscoveryInProgress
from datafoundation.connect.egress import policy_from_settings
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.service import SourceService
from datafoundation.policy.decision import PolicyError
from datafoundation.store import Database

router = APIRouter(prefix=API_PREFIX)


class DiscoveryAccepted(BaseModel):
    job_id: UUID
    discovery_id: UUID


@page_route(
    router,
    "POST",
    "/sources/{id}/discover",
    spec=RouteSpec(feature="df.source.manage", resource=("source", "manage"), mutating=True),
    response_model=DiscoveryAccepted,
    status_code=202,
)
async def discover_source(request: Request, id: UUID) -> DiscoveryAccepted:
    principal = current_principal(request)
    settings: Settings = request.app.state.settings
    db: Database = request.app.state.db
    service = SourceService(
        db,
        settings.master_key,
        policy_from_settings(settings),
        previous=settings.master_key_previous,
    )
    try:
        ticket = await service.discover(principal, id, request_id=UUID(request.state.request_id))
    except DiscoveryInProgress as exc:
        details = {"job_id": str(exc.job_id)} if exc.job_id is not None else None
        raise ApiError("discovery_in_progress", details=details) from None
    except (SourceConflict, PolicyError) as exc:
        code = str(exc)
        raise ApiError(code if code in ERROR_STATUS else "permission_denied") from None
    return DiscoveryAccepted(job_id=ticket.job_id, discovery_id=ticket.discovery_id)
