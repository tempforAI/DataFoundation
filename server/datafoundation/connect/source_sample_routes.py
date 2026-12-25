"""Manager-only source object samples. Hidden/foreign objects are indistinct 404s."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel

from datafoundation.api.errors import ApiError
from datafoundation.api.routes import API_PREFIX, RouteSpec, current_principal, page_route
from datafoundation.connect.source_sample import SampleAdmission, SampleFailure, sample_object

router = APIRouter(prefix=API_PREFIX)


class SampleColumnOut(BaseModel):
    name: str
    logical_type: str


class SampleOut(BaseModel):
    columns: list[SampleColumnOut]
    rows: list[list[str | None]]
    truncated: bool


@page_route(
    router,
    "GET",
    "/sources/{id}/objects/{object_id}/sample",
    spec=RouteSpec(resource=("source", "manage"), mutating=False),
    response_model=SampleOut,
)
async def sample(
    request: Request,
    id: UUID,
    object_id: UUID,
    limit: Annotated[int, Query(ge=1, le=20)] = 20,
) -> SampleOut:
    state = request.app.state
    gate = getattr(state, "source_sample_admission", None)
    if not isinstance(gate, SampleAdmission):
        gate = SampleAdmission()
        state.source_sample_admission = gate
    try:
        result = await sample_object(
            state.db,
            state.settings,
            gate,
            current_principal(request),
            id,
            object_id,
            UUID(request.state.request_id),
            limit,
        )
    except SampleFailure as exc:
        raise ApiError(exc.code) from None
    return SampleOut(
        columns=[SampleColumnOut(name=c.name, logical_type=c.logical_type) for c in result.columns],
        rows=[list(row) for row in result.rows],
        truncated=result.truncated,
    )
