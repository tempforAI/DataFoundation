"""Typed phase-one catalog browsing: discover-filtered, never raw source data."""

from __future__ import annotations

from typing import Literal, TypedDict
from uuid import UUID

from fastapi import APIRouter, Request

from datafoundation.api.error_codes import ERROR_STATUS
from datafoundation.api.errors import ApiError
from datafoundation.api.routes import RouteSpec, current_principal, page_route
from datafoundation.connect.repository import SourceConflict
from datafoundation.gateway.service import QueryService
from datafoundation.policy.decision import PolicyError

from .catalog_read import CatalogRead, DatasetList, SearchOut, TreeOut
from .catalog_registration import CatalogRegistration, DatasetRegistration, RegisteredDataset

router = APIRouter(prefix="/api/v1")
_READ = RouteSpec(feature="df.catalog.view", mutating=False)
_REGISTER = RouteSpec(feature="df.dataset.manage", resource=("source", "manage"), mutating=True)


def _error(exc: SourceConflict | PolicyError) -> ApiError:
    code = str(exc)
    return ApiError(code if code in ERROR_STATUS else "permission_denied")


class _StaleFilter(TypedDict, total=False):
    stale: bool


@page_route(router, "GET", "/catalog/search", spec=_READ, response_model=SearchOut)
async def search_catalog(
    request: Request, q: str = "", kinds: str = "dataset,action", limit: int = 20
) -> SearchOut:
    try:
        return await CatalogRead(request.app.state.db).search(
            current_principal(request), q, tuple(kinds.split(",")), limit
        )
    except (SourceConflict, PolicyError) as exc:
        raise _error(exc) from None


@page_route(router, "GET", "/catalog/tree", spec=_READ, response_model=TreeOut)
async def catalog_tree(request: Request, purpose: Literal["query"] = "query") -> TreeOut:
    try:
        service = getattr(request.app.state, "query_service", None)
        postgres_settings = (
            service.settings
            if isinstance(service, QueryService)
            and service.db is request.app.state.db
            and service.publisher is not None
            and service.registry.runtime.federated is not None
            else None
        )
        read = CatalogRead(request.app.state.db)
        return await read.tree(current_principal(request), postgres_settings=postgres_settings)
    except (SourceConflict, PolicyError) as exc:
        raise _error(exc) from None


@page_route(router, "GET", "/datasets", spec=_READ, response_model=DatasetList)
async def list_datasets(
    request: Request,
    space: str | None = None,
    kind: Literal["federated", "lake", "api"] | None = None,
    q: str = "",
    quality_status: Literal["ok", "warn", "failed", "unknown"] | None = None,
    owner_id: UUID | None = None,
    limit: int = 50,
    offset: int = 0,
    sort: str = "full_name",
    stale: Literal["true", "false"] | None = None,
) -> DatasetList:
    stale_filter: _StaleFilter = {}
    if stale is not None:
        if len(request.query_params.getlist("stale")) > 1:
            raise ApiError("validation_failed")
        stale_filter["stale"] = stale == "true"
    try:
        return await CatalogRead(request.app.state.db).list(
            current_principal(request),
            space=space,
            kind=kind,
            q=q,
            quality_status=quality_status,
            owner_id=owner_id,
            limit=limit,
            offset=offset,
            sort=sort,
            **stale_filter,
        )
    except (SourceConflict, PolicyError) as exc:
        raise _error(exc) from None


@page_route(
    router, "POST", "/datasets", spec=_REGISTER, status_code=201, response_model=RegisteredDataset
)
async def register_dataset(request: Request, body: DatasetRegistration) -> RegisteredDataset:
    try:
        availability = getattr(request.app.state, "ai_catalog_available", False)
        ready = await availability() if callable(availability) else availability
        return await CatalogRegistration(request.app.state.db).register(
            current_principal(request),
            body,
            catalog_ready=ready is True,
            request_id=UUID(request.state.request_id) if ready is True else None,
        )
    except (SourceConflict, PolicyError) as exc:
        raise _error(exc) from None
