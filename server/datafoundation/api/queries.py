"""Authenticated P1-10 API router. App composition supplies QueryService."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from datafoundation.api.errors import ApiError
from datafoundation.api.routes import API_PREFIX, RouteSpec, current_principal, page_route
from datafoundation.gateway.rewrite import GatewayError
from datafoundation.gateway.service import QueryLimits, QueryService

router = APIRouter(prefix=API_PREFIX)


class LimitsInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    max_rows: int | None = Field(default=None, ge=1, le=10_000)
    timeout_seconds: int | None = Field(default=None, ge=1, le=30)


class QueryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    sql: str
    context: Literal["console", "dataset_sample"]
    limits: LimitsInput = Field(default_factory=LimitsInput)


class QueryColumn(BaseModel):
    name: str
    type: str
    masked: bool


class AppliedDataset(BaseModel):
    name: str
    row_filtered: bool
    masked_columns: list[str]


class AppliedFilters(BaseModel):
    filtered: bool
    summary: str
    datasets: list[AppliedDataset]


class QueryResponse(BaseModel):
    query_id: UUID
    columns: list[QueryColumn]
    rows: list[list[Any]]
    row_count: int
    truncated: bool
    truncated_by: Literal["rows", "bytes"] | None
    elapsed_ms: int
    applied: AppliedFilters


class HistoryItem(BaseModel):
    query_id: UUID | None
    occurred_at: datetime
    duration_ms: int
    status: str
    error_code: str
    sql_preview: str
    rows_returned: int


class HistoryResponse(BaseModel):
    items: list[HistoryItem]
    total: int


def _service(request: Request) -> QueryService:
    instance = getattr(request.app.state, "query_service", None)
    if not isinstance(instance, QueryService):
        raise ApiError("engine_unavailable")
    return instance


@page_route(
    router,
    "POST",
    "/queries",
    spec=RouteSpec(login_only=True, mutating=True),
    response_model=QueryResponse,
)
async def execute_query(request: Request, body: QueryInput) -> dict[str, Any]:
    principal = current_principal(request)
    service = _service(request)
    try:
        result = await service.execute(
            principal,
            body.sql,
            UUID(request.state.request_id),
            channel="sql" if body.context == "console" else "web",
            limits=QueryLimits(body.limits.max_rows, body.limits.timeout_seconds),
        )
    except GatewayError as exc:
        raise ApiError(exc.code) from None
    return asdict(result)


@page_route(
    router,
    "POST",
    "/queries/{query_id}/cancel",
    spec=RouteSpec(login_only=True, mutating=True),
    status_code=204,
)
async def cancel_query(request: Request, query_id: UUID) -> Response:
    if not await _service(request).cancel(current_principal(request), query_id):
        raise ApiError("query_not_found")
    return Response(status_code=204)


@page_route(
    router,
    "GET",
    "/queries/history",
    spec=RouteSpec(feature="df.sql.use", mutating=False),
    response_model=HistoryResponse,
)
async def query_history(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
) -> dict[str, Any]:
    p = current_principal(request)
    async with request.app.state.db.in_tenant(p.tenant_id) as tx:
        rows = await tx.fetch(
            """SELECT query_id,occurred_at,duration_ms,status,error_code,
            left(sql_text,200) AS sql_preview,
            rows_returned FROM df.access_log WHERE tenant_id=$1 AND principal_kind='member'
            AND principal_id=$2 AND channel='sql'
            ORDER BY occurred_at DESC,seq DESC LIMIT $3 OFFSET $4""",
            p.tenant_id,
            str(p.user_id),
            limit,
            offset,
        )
        total = await tx.fetchval(
            """SELECT count(*) FROM df.access_log WHERE tenant_id=$1 AND principal_kind='member'
            AND principal_id=$2 AND channel='sql'""",
            p.tenant_id,
            str(p.user_id),
        )
    return {"items": [dict(row) for row in rows], "total": total}
