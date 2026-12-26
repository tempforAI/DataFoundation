"""Authenticated enqueue and explicit user review of catalog suggestions."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from datafoundation.api.error_codes import ERROR_STATUS
from datafoundation.api.errors import ApiError
from datafoundation.api.routes import LOGIN, RouteSpec, current_principal, page_route
from datafoundation.connect.repository import SourceConflict

from .catalog_service import CatalogService
from .errors import AiError

router = APIRouter(prefix="/api/v1")
_WRITE = RouteSpec(login_only=True, mutating=True)


class JobOut(BaseModel):
    job_id: UUID


class DatasetRef(BaseModel):
    id: UUID
    name: str


class SuggestionOut(BaseModel):
    id: UUID
    dataset: DatasetRef
    column_name: str | None
    field: Literal["label", "description", "row_meaning", "semantic_type", "sensitivity"]
    suggested_value: Any
    current_value: Any
    source: Literal["rule", "model"]
    confidence: float | None
    evidence: str
    status: Literal["pending", "accepted", "rejected", "superseded"]
    created_at: datetime


class Suggestions(BaseModel):
    items: list[SuggestionOut]
    total: int


class AcceptBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: Any = None


class DecisionBody(AcceptBody):
    id: UUID
    op: Literal["accept", "reject"]


class BatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decisions: list[DecisionBody] = Field(min_length=1, max_length=200)


class Failed(BaseModel):
    id: UUID
    code: str


class BatchOut(BaseModel):
    applied: list[UUID]
    failed: list[Failed]


def _error(exc: AiError | SourceConflict) -> ApiError:
    code = str(exc)
    return ApiError(code if code in ERROR_STATUS else "permission_denied")


@page_route(
    router,
    "POST",
    "/catalog/datasets/{name}/ai-describe",
    spec=_WRITE,
    status_code=202,
    response_model=JobOut,
)
async def enqueue_catalog(request: Request, name: str) -> JobOut:
    # Do not enqueue work into an unmounted job regime.
    availability = getattr(request.app.state, "ai_catalog_available", False)
    ready = await availability() if callable(availability) else availability
    if ready is not True:
        raise ApiError("ai_unavailable")
    service = CatalogService(request.app.state.db)
    try:
        return JobOut(
            job_id=await service.enqueue(
                current_principal(request), name, UUID(request.state.request_id)
            )
        )
    except (AiError, SourceConflict) as exc:
        raise _error(exc) from None


@page_route(router, "GET", "/catalog/suggestions", spec=LOGIN, response_model=Suggestions)
async def list_suggestions(
    request: Request,
    dataset_id: UUID | None = None,
    status: str = "pending",
    limit: int = 50,
    offset: int = 0,
) -> Suggestions:
    try:
        items, total = await CatalogService(request.app.state.db).list(
            current_principal(request), dataset_id, status, limit, offset
        )
        return Suggestions(items=[SuggestionOut.model_validate(i) for i in items], total=total)
    except (AiError, SourceConflict) as exc:
        raise _error(exc) from None


@page_route(
    router, "POST", "/catalog/suggestions/{id}/accept", spec=_WRITE, response_model=SuggestionOut
)
async def accept_suggestion(
    request: Request, id: UUID, body: AcceptBody | None = None
) -> SuggestionOut:
    try:
        result = await CatalogService(request.app.state.db).decide_suggestion(
            current_principal(request), id, accept=True, value=body.value if body else None
        )
        return SuggestionOut.model_validate(result)
    except (AiError, SourceConflict) as exc:
        raise _error(exc) from None


@page_route(
    router, "POST", "/catalog/suggestions/{id}/reject", spec=_WRITE, response_model=SuggestionOut
)
async def reject_suggestion(request: Request, id: UUID) -> SuggestionOut:
    try:
        result = await CatalogService(request.app.state.db).decide_suggestion(
            current_principal(request), id, accept=False
        )
        return SuggestionOut.model_validate(result)
    except (AiError, SourceConflict) as exc:
        raise _error(exc) from None


@page_route(router, "POST", "/catalog/suggestions/decide", spec=_WRITE, response_model=BatchOut)
async def decide_batch(request: Request, body: BatchBody) -> BatchOut:
    service = CatalogService(request.app.state.db)
    principal = current_principal(request)
    if len({d.id for d in body.decisions}) != len(body.decisions):
        raise ApiError("validation_failed")
    applied = []
    failed = []
    for decision in body.decisions:
        try:
            await service.decide_suggestion(
                principal, decision.id, accept=decision.op == "accept", value=decision.value
            )
            applied.append(decision.id)
        except (AiError, SourceConflict) as exc:
            failed.append(Failed(id=decision.id, code=_error(exc).code))
    return BatchOut(applied=applied, failed=failed)
