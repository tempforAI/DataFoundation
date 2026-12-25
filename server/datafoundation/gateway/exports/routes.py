"""Authenticated query CSV/XLSX export routes; activate only with proven worker wiring."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, BinaryIO, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.background import BackgroundTask

from datafoundation.api.errors import ApiError
from datafoundation.api.routes import API_PREFIX, RouteSpec, current_principal, page_route
from datafoundation.config import Role
from datafoundation.gateway.rewrite import GatewayError
from datafoundation.gateway.service import QueryService

from .jobs import submit_query_csv
from .repository import ExportNotFound, consume_download_file, issue_download

router = APIRouter(prefix=API_PREFIX)


class ExportRequest(BaseModel):
    """Only query CSV/XLSX are advertised; other kinds fail validation."""

    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["query"]
    format: Literal["csv", "xlsx"]
    sql: str = Field(min_length=1, max_length=100_000)


class ExportError(BaseModel):
    code: str
    message: str


class ExportResponse(BaseModel):
    id: UUID
    kind: str
    format: str
    status: str
    row_count: int | None
    byte_size: int | None
    truncated: bool
    error: ExportError | None
    created_at: datetime
    finished_at: datetime | None
    file_available: bool
    downloaded_at: datetime | None


class ExportList(BaseModel):
    items: list[ExportResponse]
    total: int


class LinkResponse(BaseModel):
    url: str
    expires_at: datetime


_COLUMNS = """id,kind,format,status,row_count,byte_size,truncated,error_code,
created_at,finished_at,downloaded_at,
(status='succeeded' AND file_deleted_at IS NULL AND file_path IS NOT NULL
 AND downloaded_at IS NULL AND finished_at>clock_timestamp()-interval '24 hours')
 AS file_available"""


def _payload(row: Any) -> dict[str, Any]:
    out = dict(row)
    error = out.pop("error_code", "")
    message = {
        "query_resource_exceeded": "导出超过资源或单元格格式限制",
        "query_runtime_error": "导出结果含不支持的数据格式",
    }.get(error, "导出未完成")
    out["error"] = {"code": error, "message": message} if error else None
    return out


def _service(request: Request) -> QueryService:
    service = getattr(request.app.state, "query_service", None)
    if not isinstance(service, QueryService):
        raise ApiError("engine_unavailable")
    return service


def _root(request: Request) -> Path:
    return _service(request).registry.runtime.data_dir


async def _worker(request: Request, *, audit: bool = False) -> None:
    # Only actual budget-validated worker or shared-cache embedded runtime
    # heartbeats carry their respective capability suffix. Generic ones never do.
    settings = request.app.state.settings
    if settings.role is not Role.SERVER or settings.tier != 1:
        raise ApiError("worker_required")
    async with request.app.state.db.platform() as tx:
        if (
            await tx.fetchval(
                """SELECT EXISTS(SELECT 1 FROM df.df_worker_heartbeats
            WHERE beat_at>clock_timestamp()-interval '90 seconds'
            AND ((role='worker' AND split_part(worker_id,':',3) ~ $2)
              OR ($1 AND role='embedded'
                AND split_part(worker_id,':',3) ~ $3)))""",
                bool(settings.jobs_embedded),
                r"^export-audit-(catalog-)?[0-9a-f]{8}$"
                if audit
                else r"^export-(audit-)?(catalog-)?[0-9a-f]{8}$",
                r"^embedded-export-audit-(catalog-)?[0-9a-f]{8}$"
                if audit
                else r"^embedded-export-(audit-)?(catalog-)?[0-9a-f]{8}$",
            )
            is not True
        ):
            raise ApiError("worker_required")


async def _fetch(request: Request, export_id: UUID) -> dict[str, Any]:
    p = current_principal(request)
    async with request.app.state.db.in_tenant(p.tenant_id) as tx:
        row = await tx.fetchrow(
            f"""SELECT {_COLUMNS} FROM df.exports WHERE tenant_id=$1
            AND requested_by=$2 AND id=$3""",  # noqa: S608
            p.tenant_id,
            p.user_id,
            export_id,
        )
    if row is None:
        raise ApiError("export_not_found")
    return _payload(row)


@page_route(
    router,
    "POST",
    "/exports",
    spec=RouteSpec(feature="df.sql.use", mutating=True),
    response_model=ExportResponse,
    status_code=202,
)
async def submit(request: Request, body: ExportRequest) -> dict[str, Any]:
    await _worker(request)
    try:
        queued = await submit_query_csv(
            _service(request),
            current_principal(request),
            body.sql,
            UUID(request.state.request_id),
            format=body.format,
        )
    except GatewayError as exc:
        raise ApiError(exc.code) from None
    return await _fetch(request, queued.id)


@page_route(
    router,
    "GET",
    "/exports",
    spec=RouteSpec(login_only=True, mutating=False),
    response_model=ExportList,
)
async def list_exports(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
) -> dict[str, Any]:
    p = current_principal(request)
    async with request.app.state.db.in_tenant(p.tenant_id) as tx:
        rows = await tx.fetch(
            f"""SELECT {_COLUMNS} FROM df.exports WHERE tenant_id=$1 AND requested_by=$2
            ORDER BY created_at DESC,id DESC LIMIT $3 OFFSET $4""",  # noqa: S608
            p.tenant_id,
            p.user_id,
            limit,
            offset,
        )
        total = await tx.fetchval(
            "SELECT count(*) FROM df.exports WHERE tenant_id=$1 AND requested_by=$2",
            p.tenant_id,
            p.user_id,
        )
    return {"items": [_payload(row) for row in rows], "total": total}


@page_route(
    router,
    "GET",
    "/exports/{export_id}",
    spec=RouteSpec(login_only=True, mutating=False),
    response_model=ExportResponse,
)
async def export_detail(request: Request, export_id: UUID) -> dict[str, Any]:
    return await _fetch(request, export_id)


@page_route(
    router,
    "POST",
    "/exports/{export_id}/download-link",
    spec=RouteSpec(login_only=True, mutating=True),
    response_model=LinkResponse,
)
async def download_link(request: Request, export_id: UUID) -> dict[str, Any]:
    try:
        link = await issue_download(
            request.app.state.db, _root(request), current_principal(request), export_id
        )
    except ExportNotFound:
        raise ApiError("export_not_found") from None
    return {
        "url": f"{API_PREFIX}/exports/{export_id}/download?token={link.token}",
        "expires_at": link.expires_at,
    }


def _chunks(stream: BinaryIO) -> Iterator[bytes]:
    try:
        while data := stream.read(64 * 1024):
            yield data
    finally:
        stream.close()


@page_route(
    router, "GET", "/exports/{export_id}/download", spec=RouteSpec(login_only=True, mutating=False)
)
async def download(
    request: Request, export_id: UUID, token: str | None = None
) -> StreamingResponse:
    try:
        if token is None:
            raise ExportNotFound()
        downloaded = await consume_download_file(
            request.app.state.db, _root(request), current_principal(request), export_id, token
        )
    except ExportNotFound:
        raise ApiError("export_not_found") from None
    stream = downloaded.stream
    media = (
        "text/csv"
        if downloaded.format == "csv"
        else ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    )
    return StreamingResponse(
        _chunks(stream),
        background=BackgroundTask(stream.close),
        media_type=media,
        headers={
            "Content-Disposition": f'attachment; filename="export-{export_id}.{downloaded.format}"',
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        },
    )
