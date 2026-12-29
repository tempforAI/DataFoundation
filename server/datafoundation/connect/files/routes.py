"""Authenticated page endpoints for streaming-bounded tier-one uploads."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from datafoundation.api.error_codes import ERROR_STATUS
from datafoundation.api.errors import ApiError
from datafoundation.api.routes import RouteSpec, current_principal, page_route
from datafoundation.config import Settings
from datafoundation.connect.egress import policy_from_settings
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.service import SourceService
from datafoundation.policy.decision import PolicyError
from datafoundation.store import Database

from .preflight import FileFailure
from .service import FileService, UploadOptions
from .snapshot import Selection

router = APIRouter(prefix="/api/v1")
_MANAGE = RouteSpec(feature="df.source.manage", resource=("source", "manage"), mutating=True)
_DISCOVER = RouteSpec(resource=("source", "discover"), mutating=False)
MAX_REQUEST = 110 * 1024 * 1024
MAX_OPTIONS = 64 * 1024


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    format: Literal["csv", "xlsx"] | None = None
    encoding: str = "auto"
    delimiter: Literal["auto", ",", ";", "\t", "|"] = "auto"
    header: Literal["auto", "true", "false"] | bool = "auto"
    sheets: list[str] = Field(default_factory=list, max_length=20)
    skip_rows: int = Field(default=0, ge=0, le=100)
    column_overrides: dict[str, Any] = Field(default_factory=dict)
    write_mode: Literal["replace", "append"] = "replace"

    def options(self) -> UploadOptions:
        if self.column_overrides or self.write_mode != "replace":
            raise FileFailure("file_parse_failed", "option_not_implemented")
        return UploadOptions(
            None if self.encoding == "auto" else self.encoding,
            self.delimiter,
            self.skip_rows,
            self.header not in ("false", False),
            self.format,
            tuple(self.sheets),
        )


class ReparseBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    options: Options


class SheetChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str
    table_name: Annotated[str, Field(min_length=1, max_length=63)]
    column_overrides: dict[str, Any] = Field(default_factory=dict)


class LandBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    sheets: list[SheetChoice] = Field(min_length=1, max_length=20)
    write_mode: Literal["replace", "append"] = "replace"
    expected_preview_job_id: UUID | None = None

    @field_validator("expected_preview_job_id", mode="before")
    @classmethod
    def _preview_job_id(cls, value: Any) -> UUID | None:
        if value is None or isinstance(value, UUID):
            return value
        if not isinstance(value, str):
            raise ValueError("preview job id must be a canonical UUID")
        try:
            parsed = UUID(value)
        except ValueError:
            raise ValueError("preview job id must be a canonical UUID") from None
        if str(parsed) != value.lower():
            raise ValueError("preview job id must be a canonical UUID")
        return parsed


class JobResponse(BaseModel):
    job_id: UUID


class UploadResponse(JobResponse):
    file_version_id: UUID


class FileVersionResponse(BaseModel):
    id: UUID
    source_id: UUID
    file_name: str
    size_bytes: int
    sha256: str
    format: str | None
    encoding: str
    encoding_confidence: float | None
    options: dict[str, Any]
    sheets: list[dict[str, Any]]
    status: str
    error_code: str
    error_details: dict[str, Any] | None
    job_id: UUID | None
    original_deleted_at: datetime | None
    created_at: datetime
    parsed_at: datetime | None


def _service(request: Request) -> FileService:
    settings: Settings = request.app.state.settings
    db: Database = request.app.state.db
    return FileService(
        db,
        SourceService(
            db,
            settings.master_key,
            policy_from_settings(settings),
            previous=settings.master_key_previous,
        ),
        Path(settings.data_dir),
        tier=settings.tier,
    )


def _error(exc: Exception, *, version: bool = False) -> ApiError:
    if isinstance(exc, PolicyError):
        return ApiError("permission_denied")
    if isinstance(exc, SourceConflict):
        code = str(exc)
        if version and code == "source_not_found":
            code = "file_version_not_found"
    elif isinstance(exc, FileFailure):
        code = exc.code
    else:
        code = "bad_request"
    if code not in ERROR_STATUS:
        code = "file_parse_failed"
    details = {"limit": exc.limit} if isinstance(exc, FileFailure) and exc.limit else None
    return ApiError(code, details=details)


async def _bounded(request: Request) -> AsyncGenerator[bytes, None]:
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_REQUEST:
            raise MultiPartException("file_too_large")
        yield chunk


async def _chunks(upload: UploadFile) -> AsyncIterator[bytes]:
    while chunk := await upload.read(65536):
        yield chunk


@page_route(
    router,
    "POST",
    "/sources/{id}/files",
    spec=_MANAGE,
    status_code=202,
    response_model=UploadResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["file"],
                        "properties": {
                            "file": {"type": "string", "format": "binary"},
                            "options": {
                                "type": "string",
                                "description": "JSON file parsing options",
                            },
                        },
                    },
                }
            },
        }
    },
)
async def upload(id: UUID, request: Request) -> UploadResponse:
    principal, service = current_principal(request), _service(request)
    try:
        # Auth, source and worker presence are checked before reading the body.
        await service.prepare_upload(principal, id)
        content_type = request.headers.get("content-type", "")
        if not content_type.lower().startswith("multipart/form-data;"):
            raise ApiError("bad_request")
        content_len = request.headers.get("content-length")
        if content_len is not None:
            if not content_len.isdigit():
                raise ApiError("bad_request")
            if int(content_len) > MAX_REQUEST:
                raise ApiError("file_too_large")
        # The actual stream is independently bounded; hidden/absent/misreported
        # Content-Length cannot bypass this cap. Parser closes all spills on error.
        parser = MultiPartParser(
            request.headers, _bounded(request), max_files=1, max_fields=1, max_part_size=MAX_OPTIONS
        )
        async with asyncio.timeout(120):
            form = await parser.parse()
            try:
                if set(form) - {"file", "options"} or len(form.getlist("file")) != 1:
                    raise ApiError("bad_request")
                f = form.get("file")
                options_raw = form.get("options", "{}")
                if not isinstance(f, UploadFile) or not isinstance(options_raw, str):
                    raise ApiError("bad_request")
                options = Options.model_validate_json(options_raw).options()
                version = await service.upload(
                    principal, id, f.filename or "upload", _chunks(f), options
                )
            finally:
                await form.close()
        row = await service.view(principal, version)
        return UploadResponse(file_version_id=version, job_id=row["job_id"])
    except MultiPartException as exc:
        raise ApiError(
            "file_too_large" if exc.message == "file_too_large" else "bad_request"
        ) from None
    except (ValidationError, json.JSONDecodeError, TimeoutError):
        raise ApiError("bad_request") from None
    except (FileFailure, SourceConflict, PolicyError) as exc:
        raise _error(exc) from None


@page_route(
    router, "GET", "/file-versions/{id}", spec=_DISCOVER, response_model=FileVersionResponse
)
async def view(id: UUID, request: Request) -> FileVersionResponse:
    try:
        return FileVersionResponse.model_validate(
            await _service(request).view(current_principal(request), id)
        )
    except (FileFailure, SourceConflict, PolicyError) as exc:
        raise _error(exc, version=True) from None


@page_route(
    router,
    "POST",
    "/file-versions/{id}/reparse",
    spec=_MANAGE,
    status_code=202,
    response_model=JobResponse,
)
async def reparse(id: UUID, request: Request, body: ReparseBody) -> JobResponse:
    try:
        return JobResponse(
            job_id=await _service(request).reparse(
                current_principal(request), id, body.options.options()
            )
        )
    except (FileFailure, SourceConflict, PolicyError) as exc:
        raise _error(exc, version=True) from None


@page_route(
    router,
    "POST",
    "/file-versions/{id}/land",
    spec=_MANAGE,
    status_code=202,
    response_model=JobResponse,
)
async def land(id: UUID, request: Request, body: LandBody) -> JobResponse:
    try:
        if any(choice.column_overrides for choice in body.sheets):
            if len(body.sheets) != 1:
                raise FileFailure("file_parse_failed", "column_overrides")
            return JobResponse(
                job_id=await _service(request).land(
                    current_principal(request),
                    id,
                    tuple(Selection(choice.table_name, choice.name) for choice in body.sheets),
                    write_mode=body.write_mode,
                    column_overrides=body.sheets[0].column_overrides,
                    expected_preview_job_id=body.expected_preview_job_id,
                )
            )
        if body.expected_preview_job_id is not None:
            raise FileFailure("file_parse_failed", "preview_condition_without_override")
        return JobResponse(
            job_id=await _service(request).land(
                current_principal(request),
                id,
                tuple(Selection(choice.table_name, choice.name) for choice in body.sheets),
                write_mode=body.write_mode,
            )
        )
    except (FileFailure, SourceConflict, PolicyError) as exc:
        raise _error(exc, version=True) from None
