"""Master-data synchronization page routes (12 §3.9).

The caller registers only with a real, authorized source/target coordinator.
A component test may explicitly inject a synthetic coordinator; there's no
production default that silently succeeds or substitutes example data.
"""

from __future__ import annotations

import csv
import io
import json
from uuid import UUID, uuid4

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from datafoundation.api.errors import ApiError
from datafoundation.api.routes import API_PREFIX, RouteSpec, current_principal, page_route
from datafoundation.audit.oplog import Actor, record
from datafoundation.connect.master_sync.coordinator import (
    MasterSyncCoordinator,
    _snapshot,
    parse_spec,
)
from datafoundation.connect.master_sync.execution import UpstreamError
from datafoundation.connect.master_sync.mapping import MappingError
from datafoundation.store.db import Row

_READ = RouteSpec(feature="df.master_sync.manage", mutating=False)
_WRITE = RouteSpec(feature="df.master_sync.manage", mutating=True)


def _none_delete() -> dict[str, object]:
    return {"mode": "none"}


class MasterSyncInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str | None = None
    name: str = Field(min_length=1, max_length=50)
    source_dataset_id: UUID
    object_type: str
    identity: dict[str, object]
    fields: list[dict[str, object]] = Field(max_length=500)
    filter: str = Field(default="", max_length=2000)
    schedule: dict[str, object]
    delete_policy: dict[str, object] = Field(default_factory=_none_delete)
    batch_size: int = Field(default=500, ge=1, le=500)
    enabled: bool = False
    owner_id: UUID | None = None


class RunInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    full: bool = False


def _mapping_view(row: Row) -> dict[str, object]:
    out = dict(row)
    for k in ("identity", "fields", "schedule", "delete_policy", "invalid_reason", "last_run"):
        if k in out and isinstance(out[k], str):
            out[k] = json.loads(out[k])
    return out


def _run_view(row: Row) -> dict[str, object]:
    result = dict(row)
    result.pop("source_fingerprint", None)
    checkpoint = result["checkpoint"]
    if isinstance(checkpoint, bytes):
        result["checkpoint"] = checkpoint.hex()
    return result


def _error(exc: MappingError | UpstreamError) -> ApiError:
    if isinstance(exc, UpstreamError):
        if exc.status == 403:
            return ApiError("permission_denied")
        if exc.status == 404:
            return ApiError("mapping_invalid")
        return ApiError("zens_unavailable")
    if exc.code in {
        "master_sync_not_found",
        "master_sync_running",
        "permission_denied",
        "schedule_cron_invalid",
    }:
        return ApiError(exc.code)
    return ApiError(
        "mapping_invalid",
        details={
            "problems": [
                {"path": exc.property_key or "mapping", "code": exc.code, "message": "映射配置无效"}
            ]
        },
    )


def _csv_safe(value: object) -> str:
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text


def create_master_router(coordinator: MasterSyncCoordinator) -> APIRouter:
    router = APIRouter(prefix=API_PREFIX, tags=["master-sync"])

    async def find(request: Request, mapping_id: UUID) -> Row:
        actor = current_principal(request)
        async with coordinator.db.in_tenant(actor.tenant_id) as tx:
            row = await tx.fetchrow("SELECT * FROM df.master_syncs WHERE id=$1", mapping_id)
        if row is None:
            raise ApiError("master_sync_not_found")
        return row

    @page_route(router, "GET", "/master-syncs", spec=_READ)
    async def master_sync_list(
        request: Request, limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)
    ) -> dict[str, object]:
        actor = current_principal(request)
        async with coordinator.db.in_tenant(actor.tenant_id) as tx:
            rows = await tx.fetch(
                """SELECT s.*,(SELECT row_to_json(r) FROM df.master_sync_runs r
                     WHERE r.master_sync_id=s.id
                     ORDER BY r.created_at DESC,r.id LIMIT 1) AS last_run
                      FROM df.master_syncs s ORDER BY s.key LIMIT $1 OFFSET $2""",
                limit,
                offset,
            )
            count = await tx.fetchval("SELECT count(*) FROM df.master_syncs")
        # Last-run fingerprint is server-internal.
        items = []
        for row in rows:
            view = _mapping_view(row)
            last = view.get("last_run")
            if isinstance(last, dict):
                last.pop("source_fingerprint", None)
            items.append(view)
        return {"items": items, "total": count}

    async def save(
        request: Request, body: MasterSyncInput, existing: Row | None
    ) -> dict[str, object]:
        actor = current_principal(request)
        if existing is None and body.key is None or existing is not None and body.key is not None:
            raise ApiError("mapping_invalid")
        if body.schedule.get("type") != "manual":
            # No periodic source-reader scheduling is installed in this component.
            # Accepting an enabled cron prematurely would report a schedule that cannot run.
            raise ApiError("schedule_cron_invalid")
        values = body.model_dump() | {
            "id": existing["id"] if existing else uuid4(),
            "key": existing["key"] if existing else body.key,
            "owner_id": body.owner_id or (existing["owner_id"] if existing else actor.user_id),
        }
        try:
            spec = parse_spec(values, actor.tenant_id)
            mapping_id = await coordinator.save(
                spec, actor.user_id, body.schedule, update=existing is not None
            )
        except (MappingError, UpstreamError) as exc:
            raise _error(exc) from None
        return _mapping_view(await find(request, mapping_id))

    @page_route(router, "POST", "/master-syncs", spec=_WRITE, status_code=201)
    async def master_sync_create(request: Request, body: MasterSyncInput) -> dict[str, object]:
        return await save(request, body, None)

    @page_route(router, "GET", "/master-syncs/{mapping_id}", spec=_READ)
    async def master_sync_get(request: Request, mapping_id: UUID) -> dict[str, object]:
        return _mapping_view(await find(request, mapping_id))

    @page_route(router, "PUT", "/master-syncs/{mapping_id}", spec=_WRITE)
    async def master_sync_update(
        request: Request, mapping_id: UUID, body: MasterSyncInput
    ) -> dict[str, object]:
        return await save(request, body, await find(request, mapping_id))

    @page_route(router, "DELETE", "/master-syncs/{mapping_id}", spec=_WRITE, status_code=204)
    async def master_sync_delete(request: Request, mapping_id: UUID) -> Response:
        actor = current_principal(request)
        async with coordinator.db.in_tenant(actor.tenant_id) as tx:
            try:
                _p, features = await _snapshot(tx, actor.tenant_id, actor.user_id)
            except MappingError as exc:
                raise _error(exc) from None
            if "df.master_sync.manage" not in features:
                raise ApiError("permission_denied")
            found = await tx.fetchrow(
                "SELECT id FROM df.master_syncs WHERE id=$1 FOR UPDATE", mapping_id
            )
            if found is None:
                raise ApiError("master_sync_not_found")
            if await tx.fetchval(
                """SELECT EXISTS(SELECT 1 FROM df.master_sync_runs WHERE master_sync_id=$1
                                   AND status IN ('queued','running'))""",
                mapping_id,
            ):
                raise ApiError("master_sync_running")
            # Only local configuration/state; never issue any upstream deletion.
            await tx.execute("DELETE FROM df.master_syncs WHERE id=$1", mapping_id)
            await record(
                tx,
                tenant_id=actor.tenant_id,
                action="master_sync.delete",
                actor=Actor("member", str(actor.user_id)),
                target_type="master_sync",
                target_id=str(mapping_id),
            )
        return Response(status_code=204)

    @page_route(router, "POST", "/master-syncs/{mapping_id}/run", spec=_WRITE, status_code=202)
    async def master_sync_run(
        request: Request, mapping_id: UUID, body: RunInput
    ) -> dict[str, UUID]:
        actor = current_principal(request)
        try:
            result = await coordinator.enqueue_run(
                actor.tenant_id, actor.user_id, mapping_id, full=body.full
            )
        except MappingError as exc:
            raise _error(exc) from None
        return {"run_id": result.run_id, "job_id": result.job_id}

    @page_route(router, "GET", "/master-syncs/{mapping_id}/runs", spec=_READ)
    async def master_sync_runs(
        request: Request,
        mapping_id: UUID,
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0),
    ) -> dict[str, object]:
        await find(request, mapping_id)
        actor = current_principal(request)
        async with coordinator.db.in_tenant(actor.tenant_id) as tx:
            rows = await tx.fetch(
                """SELECT * FROM df.master_sync_runs WHERE master_sync_id=$1
                   ORDER BY created_at DESC,id LIMIT $2 OFFSET $3""",
                mapping_id,
                limit,
                offset,
            )
            total = await tx.fetchval(
                "SELECT count(*) FROM df.master_sync_runs WHERE master_sync_id=$1", mapping_id
            )
        return {"items": [_run_view(r) for r in rows], "total": total}

    @page_route(router, "GET", "/master-syncs/{mapping_id}/runs/{run_id}/problems.csv", spec=_READ)
    async def master_sync_problems(request: Request, mapping_id: UUID, run_id: UUID) -> Response:
        actor = current_principal(request)
        async with coordinator.db.in_tenant(actor.tenant_id) as tx:
            found = await tx.fetchval(
                "SELECT EXISTS(SELECT 1 FROM df.master_sync_runs"
                " WHERE id=$1 AND master_sync_id=$2)",
                run_id,
                mapping_id,
            )
            if not found:
                raise ApiError("master_sync_not_found")
            rows = await tx.fetch(
                """SELECT row_number,identity_value,property,code,message
                   FROM df.master_sync_problems WHERE run_id=$1 ORDER BY seq LIMIT 5000""",
                run_id,
            )
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        keys = ("row_number", "identity_value", "property", "code", "message")
        writer.writerow(keys)
        for row in rows:
            writer.writerow([_csv_safe(row[k]) for k in keys])
        return Response(
            buffer.getvalue().encode("utf-8-sig"),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="problems-{run_id}.csv"'},
        )

    return router
