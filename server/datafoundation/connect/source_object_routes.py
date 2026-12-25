"""Authenticated source discovery object page, current verified metadata only."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel

from datafoundation.api.errors import ApiError
from datafoundation.api.routes import API_PREFIX, RouteSpec, current_principal, page_route
from datafoundation.connect.source_objects import ObjectListFailure, list_objects

router = APIRouter(prefix=API_PREFIX)


class ObjectColumn(BaseModel):
    ordinal: int
    name: str
    native_type: str
    logical_type: str
    nullable: bool
    comment: str
    inferred: bool


class SourceObject(BaseModel):
    id: UUID
    schema_name: str
    object_name: str
    object_kind: str
    row_estimate: int | None = None
    bytes_estimate: int | None = None
    primary_key: list[str]
    comment: str
    hidden: bool
    columns: list[ObjectColumn] | None = None
    registered_dataset_id: UUID | None = None


class DiscoveryInfo(BaseModel):
    id: UUID
    seq: int
    finished_at: datetime
    truncated: bool
    diff: dict[str, Any]


class SourceObjects(BaseModel):
    discovery: DiscoveryInfo
    items: list[SourceObject]
    total: int


@page_route(
    router,
    "GET",
    "/sources/{id}/objects",
    spec=RouteSpec(resource=("source", "discover"), mutating=False),
    response_model=SourceObjects,
    response_model_exclude_none=True,
)
async def objects(
    request: Request,
    id: UUID,
    q: Annotated[str, Query(max_length=100)] = "",
    kind: Literal["table", "view", "endpoint", "sheet", "csv"] | None = None,
    include: Literal["columns"] | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
) -> dict[str, Any]:
    try:
        return await list_objects(
            request.app.state.db,
            current_principal(request),
            id,
            q=q,
            kind=kind,
            include_columns=include == "columns",
            limit=limit,
            offset=offset,
        )
    except ObjectListFailure as exc:
        raise ApiError(exc.code) from None
