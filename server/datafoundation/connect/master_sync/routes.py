"""Master-data synchronization page routes (12 §3.9).

The caller registers only with a real, authorized source/target coordinator.
A component test may explicitly inject a synthetic coordinator; there's no
production default that silently succeeds or substitutes example data.
"""

from __future__ import annotations

import csv
import inspect
import io
import json
import re
from dataclasses import replace
from datetime import datetime
from typing import Literal, cast
from uuid import UUID, uuid4

from fastapi import APIRouter, Query, Request, Response
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StrictBool,
    model_validator,
)

from datafoundation.api.errors import ApiError
from datafoundation.api.routes import API_PREFIX, RouteSpec, current_principal, page_route
from datafoundation.audit.oplog import Actor, record
from datafoundation.connect.master_sync.coordinator import (
    MasterSyncCoordinator,
    _snapshot,
    parse_spec,
)
from datafoundation.connect.master_sync.cron import (
    cancel_unclaimed_run,
    disable_locked,
    replace_slot,
)
from datafoundation.connect.master_sync.execution import UpstreamError
from datafoundation.connect.master_sync.mapping import MappingError
from datafoundation.gateway.exports.files import safe_cell
from datafoundation.store import Database
from datafoundation.store.db import Row

_READ = RouteSpec(feature="df.master_sync.manage", mutating=False)
_WRITE = RouteSpec(feature="df.master_sync.manage", mutating=True)


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class IdentityPartBody(StrictBody):
    property: str
    column: str


class IdentityBody(StrictBody):
    mode: Literal["identity", "unique_property"]
    parts: list[IdentityPartBody] = Field(max_length=500)


class TransformBody(StrictBody):
    kind: Literal[
        "trim",
        "upper",
        "lower",
        "parse_number",
        "parse_date",
        "timezone",
        "split",
        "value_map",
        "concat",
    ]
    format: str | None = None
    timezone: str | None = None
    separator: str | None = None
    map: dict[str, JsonValue] | None = None
    columns: list[str] | None = None


class FieldBody(StrictBody):
    property: str
    column: str | list[str] | dict[str, str] | None = None
    constant: JsonValue = None
    transform: TransformBody | None = None

    @model_validator(mode="after")
    def one_value(self) -> FieldBody:
        if ("column" in self.model_fields_set) == ("constant" in self.model_fields_set):
            raise ValueError("one of column and constant is required")
        if "column" in self.model_fields_set and self.column is None:
            raise ValueError("column cannot be null")
        return self


class ScheduleBody(StrictBody):
    type: Literal["manual", "cron"]
    cron: str | None = None
    timezone: str | None = None


class MarkBody(StrictBody):
    property: str
    value: JsonValue


class DeletePolicyBody(StrictBody):
    mode: Literal["none", "mark"] = "none"
    mark: MarkBody | None = None
    unmark_value: JsonValue = None


class MasterSyncInput(StrictBody):
    key: str | None = None
    name: str = Field(min_length=1, max_length=50)
    source_dataset_id: UUID
    object_type: str
    identity: IdentityBody
    fields: list[FieldBody] = Field(max_length=500)
    filter: str = Field(default="", max_length=2000)
    schedule: ScheduleBody
    delete_policy: DeletePolicyBody = Field(default_factory=lambda: DeletePolicyBody(mode="none"))
    batch_size: int = Field(default=500, ge=1, le=500)
    enabled: StrictBool = False
    owner_id: UUID | None = None


class MasterSyncUpdate(MasterSyncInput):
    if_updated_at: AwareDatetime | None = None


class RunInput(StrictBody):
    full: StrictBool = False


class RunOut(BaseModel):
    id: UUID
    master_sync_id: UUID
    trigger: Literal["schedule", "manual", "retry"]
    full_reconcile: bool
    status: Literal["queued", "running", "succeeded", "failed", "canceled"]
    source_rows: int
    invalid_rows: int
    duplicate_rows: int
    unchanged_skipped: int
    sent: int
    created: int
    updated: int
    unchanged_by_target: int
    failed: int
    missing_in_source: int
    marked_deleted: int
    problems_count: int
    job_id: UUID | None
    requested_by: UUID | None
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime
    error_code: str
    error_message: str


class MasterSyncOut(MasterSyncInput):
    id: UUID
    key: str
    owner_id: UUID
    state: Literal["ok", "invalid", "paused_upstream"]
    invalid_reason: dict[str, str] | None
    created_by: UUID | None
    created_at: datetime
    updated_at: datetime
    last_run: RunOut | None = None


class MasterSyncCapabilities(BaseModel):
    manual: bool
    cron: bool
    min_interval_seconds: int | None


class MasterSyncList(BaseModel):
    items: list[MasterSyncOut]
    total: int


class RunList(BaseModel):
    items: list[RunOut]
    total: int


class RunCreatedOut(BaseModel):
    run_id: UUID
    job_id: UUID


_SAFE_RUN_ERRORS = {
    "mapping_invalid",
    "mapping_changed",
    "source_snapshot_changed",
    "source_too_large",
    "permission_denied",
    "zens_unavailable",
    "job_terminated",
    "field_forbidden",
    "out_of_scope",
    "source_unavailable",
    "source_disabled",
}


def _run_view(row: Row) -> RunOut:
    public = {k: row[k] for k in RunOut.model_fields if k not in {"error_code", "error_message"}}
    code = row["error_code"]
    public["error_code"] = code if code in _SAFE_RUN_ERRORS else ("mapping_invalid" if code else "")
    public["error_message"] = (
        "同步运行未完成，请查看问题清单。" if code or row["error_message"] else ""
    )
    return RunOut.model_validate(public)


def _mapping_view(row: Row) -> MasterSyncOut:
    public = {
        k: row[k] for k in MasterSyncOut.model_fields if k not in {"invalid_reason", "last_run"}
    }
    for k in ("identity", "fields", "schedule", "delete_policy"):
        if isinstance(public[k], str):
            public[k] = json.loads(public[k])
    # Do not expose raw validator output, retry checkpoints, or sealed state.
    public["invalid_reason"] = {"code": "mapping_invalid"} if row["invalid_reason"] else None
    last = row.get("last_run")
    if isinstance(last, str):
        last = json.loads(last)
    public["last_run"] = _run_view(last) if isinstance(last, dict) else None
    return MasterSyncOut.model_validate(public)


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
        "schedule_interval_too_short",
        "version_conflict",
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


_PROBLEM_CODES = _SAFE_RUN_ERRORS | {
    "identity_incomplete",
    "identity_invalid",
    "identity_duplicated_in_source",
    "type_mismatch",
    "number_invalid",
    "date_invalid",
    "date_ambiguous",
    "option_not_found",
    "member_not_found",
    "department_not_found",
    "source_column_missing",
    "payload_too_large",
    "required_property_missing",
}
_PROPERTY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def _problem_cells(row: Row, properties: frozenset[str], *, digest_bound: bool) -> list[str]:
    raw = row["identity_value"]
    digest = raw if digest_bound and isinstance(raw, str) and _DIGEST.fullmatch(raw) else ""
    prop = row["property"]
    prop = (
        prop if isinstance(prop, str) and _PROPERTY.fullmatch(prop) and prop in properties else ""
    )
    code = row["code"]
    code = code if isinstance(code, str) and code in _PROBLEM_CODES else "mapping_invalid"
    number = row["row_number"]
    number = number if type(number) is int and number > 0 else None
    # Historical rows may contain raw values/messages; never export them.
    return [safe_cell(value) for value in (number, digest, prop, code, code)]


def create_master_router(coordinator: MasterSyncCoordinator | None = None) -> APIRouter:
    router = APIRouter(prefix=API_PREFIX, tags=["master-sync"])

    def database(request: Request) -> Database:
        return coordinator.db if coordinator is not None else cast(Database, request.app.state.db)

    async def worker(request: Request) -> MasterSyncCoordinator:
        # Explicit component/real-fixture injection retains its original path.
        if coordinator is not None:
            return coordinator
        actual = getattr(request.app.state, "master_sync_coordinator", None)
        if not isinstance(actual, MasterSyncCoordinator) or actual.db is not database(request):
            raise ApiError("worker_required")
        available = getattr(request.app.state, "master_sync_available", False)
        ready = available() if callable(available) else available
        if inspect.isawaitable(ready):
            ready = await ready
        if ready is not True:
            raise ApiError("worker_required")
        return actual

    async def find(request: Request, mapping_id: UUID) -> Row:
        actor = current_principal(request)
        async with database(request).in_tenant(actor.tenant_id) as tx:
            row = await tx.fetchrow("SELECT * FROM df.master_syncs WHERE id=$1", mapping_id)
        if row is None:
            raise ApiError("master_sync_not_found")
        return row

    @page_route(
        router,
        "GET",
        "/master-syncs/capabilities",
        spec=_READ,
        response_model=MasterSyncCapabilities,
    )
    async def master_sync_capabilities(request: Request) -> MasterSyncCapabilities:
        from datafoundation.config import Settings
        from datafoundation.connect.master_sync.runtime import (
            master_available,
            master_cron_available,
        )

        actual = getattr(request.app.state, "master_sync_coordinator", None)
        settings = getattr(request.app.state, "settings", None)
        # Presentation only: never exercise an injected/fake coordinator or
        # report a marker merely because the schema supports the schedule.
        if (
            not isinstance(actual, MasterSyncCoordinator)
            or actual.db is not database(request)
            or not isinstance(settings, Settings)
        ):
            return MasterSyncCapabilities(manual=False, cron=False, min_interval_seconds=None)
        manual = await master_available(actual.db, settings)
        cron = manual and await master_cron_available(actual.db, settings)
        return MasterSyncCapabilities(
            manual=manual, cron=cron, min_interval_seconds=actual.min_interval
        )

    @page_route(
        router,
        "GET",
        "/master-syncs",
        spec=_READ,
        response_model=MasterSyncList,
        response_model_exclude_unset=True,
    )
    async def master_sync_list(
        request: Request, limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)
    ) -> MasterSyncList:
        actor = current_principal(request)
        async with database(request).in_tenant(actor.tenant_id) as tx:
            rows = await tx.fetch(
                """SELECT s.*,(SELECT row_to_json(r) FROM df.master_sync_runs r
                     WHERE r.master_sync_id=s.id
                     ORDER BY r.created_at DESC,r.id LIMIT 1) AS last_run
                      FROM df.master_syncs s ORDER BY s.key LIMIT $1 OFFSET $2""",
                limit,
                offset,
            )
            count = await tx.fetchval("SELECT count(*) FROM df.master_syncs")
        return MasterSyncList(items=[_mapping_view(row) for row in rows], total=count)

    async def save(request: Request, body: MasterSyncInput, existing: Row | None) -> MasterSyncOut:
        actor = current_principal(request)
        if existing is None and body.key is None or existing is not None and body.key is not None:
            raise ApiError("mapping_invalid")
        # A new/edited schedule requires the actual current async capability,
        # not a cached UI flag. An unchanged disable is a metadata-only path.
        cron_requested = body.schedule.type == "cron"
        stamp = body.if_updated_at if isinstance(body, MasterSyncUpdate) else None
        existing_schedule = None
        if existing is not None:
            existing_schedule = existing["schedule"]
            if isinstance(existing_schedule, str):
                existing_schedule = json.loads(existing_schedule)
        existing_cron = (
            isinstance(existing_schedule, dict) and existing_schedule.get("type") == "cron"
        )
        if (cron_requested or existing_cron) and existing is not None and stamp is None:
            raise ApiError("version_conflict")
        values = body.model_dump(exclude_unset=True, exclude={"if_updated_at"}) | {
            "filter": body.filter,
            "batch_size": body.batch_size,
            "enabled": body.enabled,
            "delete_policy": body.delete_policy.model_dump(exclude_unset=True),
            "id": existing["id"] if existing else uuid4(),
            "key": existing["key"] if existing else body.key,
            "owner_id": body.owner_id or (existing["owner_id"] if existing else actor.user_id),
        }
        try:
            spec = parse_spec(values, actor.tenant_id)
            schedule = body.schedule.model_dump(exclude_unset=True)
            if existing is not None and existing_cron and not body.enabled:
                unchanged = schedule == existing_schedule and spec == replace(
                    parse_spec(existing, actor.tenant_id), enabled=False
                )
                if unchanged:
                    # Disabling must not depend on a functioning external target.
                    async with database(request).in_tenant(actor.tenant_id) as tx:
                        _p, features = await _snapshot(tx, actor.tenant_id, actor.user_id)
                        if "df.master_sync.manage" not in features:
                            raise ApiError("permission_denied")
                        current = await tx.fetchrow(
                            "SELECT * FROM df.master_syncs WHERE id=$1 FOR UPDATE", spec.id
                        )
                        if current is None:
                            raise ApiError("master_sync_not_found")
                        if current["updated_at"] != stamp:
                            raise ApiError("version_conflict")
                        await disable_locked(tx, actor.tenant_id, spec.id, current)
                        await record(
                            tx,
                            tenant_id=actor.tenant_id,
                            action="master_sync.update",
                            actor=Actor("member", str(actor.user_id)),
                            target_type="master_sync",
                            target_id=str(spec.id),
                            after={"enabled": False},
                        )
                    return _mapping_view(await find(request, spec.id))
            actual = await worker(request)
            if cron_requested:
                capability = getattr(request.app.state, "master_sync_cron_available", None)
                if not callable(capability) or not inspect.iscoroutinefunction(capability):
                    raise ApiError("schedule_cron_invalid")
                if await capability() is not True:
                    raise ApiError("worker_required")
            mapping_id = await actual.save(
                spec,
                actor.user_id,
                schedule,
                update=existing is not None,
                cron_authorized=cron_requested,
                if_updated_at=stamp,
            )
        except (MappingError, UpstreamError) as exc:
            raise _error(exc) from None
        return _mapping_view(await find(request, mapping_id))

    @page_route(
        router,
        "POST",
        "/master-syncs",
        spec=_WRITE,
        status_code=201,
        response_model=MasterSyncOut,
        response_model_exclude_unset=True,
    )
    async def master_sync_create(request: Request, body: MasterSyncInput) -> MasterSyncOut:
        return await save(request, body, None)

    @page_route(
        router,
        "GET",
        "/master-syncs/{mapping_id}",
        spec=_READ,
        response_model=MasterSyncOut,
        response_model_exclude_unset=True,
    )
    async def master_sync_get(request: Request, mapping_id: UUID) -> MasterSyncOut:
        return _mapping_view(await find(request, mapping_id))

    @page_route(
        router,
        "PUT",
        "/master-syncs/{mapping_id}",
        spec=_WRITE,
        response_model=MasterSyncOut,
        response_model_exclude_unset=True,
    )
    async def master_sync_update(
        request: Request, mapping_id: UUID, body: MasterSyncUpdate
    ) -> MasterSyncOut:
        return await save(request, body, await find(request, mapping_id))

    @page_route(router, "DELETE", "/master-syncs/{mapping_id}", spec=_WRITE, status_code=204)
    async def master_sync_delete(
        request: Request, mapping_id: UUID, if_updated_at: AwareDatetime | None = None
    ) -> Response:
        await worker(request)
        actor = current_principal(request)
        async with database(request).in_tenant(actor.tenant_id) as tx:
            try:
                _p, features = await _snapshot(tx, actor.tenant_id, actor.user_id)
            except MappingError as exc:
                raise _error(exc) from None
            if "df.master_sync.manage" not in features:
                raise ApiError("permission_denied")
            found = await tx.fetchrow(
                "SELECT id,schedule,updated_at FROM df.master_syncs WHERE id=$1 FOR UPDATE",
                mapping_id,
            )
            if found is None:
                raise ApiError("master_sync_not_found")
            schedule = found["schedule"]
            if isinstance(schedule, str):
                schedule = json.loads(schedule)
            if isinstance(schedule, dict) and schedule.get("type") == "cron":
                if if_updated_at is None or found["updated_at"] != if_updated_at:
                    raise ApiError("version_conflict")
                try:
                    await cancel_unclaimed_run(tx, actor.tenant_id, mapping_id)
                    await replace_slot(tx, actor.tenant_id, mapping_id, schedule, enabled=False)
                except MappingError as exc:
                    raise _error(exc) from None
            elif await tx.fetchval(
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

    @page_route(
        router,
        "POST",
        "/master-syncs/{mapping_id}/run",
        spec=_WRITE,
        status_code=202,
        response_model=RunCreatedOut,
    )
    async def master_sync_run(request: Request, mapping_id: UUID, body: RunInput) -> RunCreatedOut:
        actual = await worker(request)
        actor = current_principal(request)
        try:
            result = await actual.enqueue_run(
                actor.tenant_id, actor.user_id, mapping_id, full=body.full
            )
        except MappingError as exc:
            raise _error(exc) from None
        return RunCreatedOut(run_id=result.run_id, job_id=result.job_id)

    @page_route(
        router, "GET", "/master-syncs/{mapping_id}/runs", spec=_READ, response_model=RunList
    )
    async def master_sync_runs(
        request: Request,
        mapping_id: UUID,
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0),
    ) -> RunList:
        await find(request, mapping_id)
        actor = current_principal(request)
        async with database(request).in_tenant(actor.tenant_id) as tx:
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
        return RunList(items=[_run_view(r) for r in rows], total=total)

    @page_route(
        router,
        "GET",
        "/master-syncs/{mapping_id}/runs/{run_id}/problems.csv",
        spec=_READ,
        response_class=Response,
        responses={
            200: {"content": {"text/csv": {"schema": {"type": "string", "format": "binary"}}}}
        },
    )
    async def master_sync_problems(request: Request, mapping_id: UUID, run_id: UUID) -> Response:
        actor = current_principal(request)
        async with database(request).in_tenant(actor.tenant_id) as tx:
            found = await tx.fetchval(
                "SELECT EXISTS(SELECT 1 FROM df.master_sync_runs"
                " WHERE id=$1 AND master_sync_id=$2)",
                run_id,
                mapping_id,
            )
            if not found:
                raise ApiError("master_sync_not_found")
            mapping = await tx.fetchrow("SELECT * FROM df.master_syncs WHERE id=$1", mapping_id)
            properties: frozenset[str] = frozenset()
            if mapping is not None and mapping["state"] == "ok":
                try:
                    spec = parse_spec(mapping, actor.tenant_id)
                    properties = frozenset(
                        [part.property for part in spec.identity_parts]
                        + [field.property for field in spec.fields]
                        + (
                            [spec.delete_policy.property]
                            if spec.delete_policy.property is not None
                            else []
                        )
                    )
                except MappingError:
                    pass
            rows = await tx.fetch(
                """SELECT p.row_number,p.identity_value,p.property,p.code,
                          (r.source_fingerprint IS NOT NULL) AS digest_bound
                   FROM df.master_sync_problems p JOIN df.master_sync_runs r
                     ON r.tenant_id=p.tenant_id AND r.id=p.run_id
                   WHERE p.run_id=$1 AND r.master_sync_id=$2 ORDER BY p.seq LIMIT 5000""",
                run_id,
                mapping_id,
            )
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        keys = ("row_number", "identity_value", "property", "code", "message")
        writer.writerow(keys)
        for row in rows:
            writer.writerow(
                _problem_cells(row, properties, digest_bound=row.get("digest_bound") is True)
            )
        return Response(
            buffer.getvalue().encode("utf-8-sig"),
            media_type="text/csv",
            headers={
                "Content-Disposition": f'attachment; filename="problems-{run_id}.csv"',
                "Cache-Control": "no-store",
            },
        )

    return router
