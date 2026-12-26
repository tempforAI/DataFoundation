"""Trusted API dataset columns/review and refresh routes (12 §3.4)."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel
from sqlglot import exp

from datafoundation.api.error_codes import ERROR_STATUS
from datafoundation.api.errors import ApiError
from datafoundation.api.routes import RouteSpec, current_principal, page_route
from datafoundation.connect.catalog_delete import CatalogDelete, DatasetDeleteBody, DatasetInUse
from datafoundation.connect.catalog_mutations import (
    CatalogMutation,
    DatasetPatch,
    RegisteredColumnsBody,
    RegisteredColumnsOut,
    apply_columns,
)
from datafoundation.connect.catalog_mutations import ColumnChange as ColumnChange
from datafoundation.connect.catalog_mutations import ColumnOut as ColumnOut
from datafoundation.connect.catalog_mutations import ColumnsBody as ColumnsBody
from datafoundation.connect.catalog_mutations import ColumnsOut as ColumnsOut
from datafoundation.connect.catalog_read import CatalogRead, DatasetDetail, safe_drift
from datafoundation.connect.catalog_refresh import (
    CatalogRefresh,
    DirectRefreshBody,
    DirectRefreshOut,
)
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.service import _active
from datafoundation.policy.decision import (
    ColumnRule,
    DatasetSpec,
    Decision,
    PolicyError,
    decide,
    decide_resource,
)
from datafoundation.policy.repository import Snapshot, load_snapshot_tx
from datafoundation.store import Database, Row, Tx
from datafoundation.tenancy.features import expand_features
from datafoundation.tenancy.principal import Principal

from .datasets import endpoint_binding, register_endpoints
from .spec import validate_spec

router = APIRouter(prefix="/api/v1")
_MANAGE = RouteSpec(feature="df.dataset.manage", resource=("dataset", "manage"), mutating=True)
_READ = RouteSpec(resource=("dataset", "discover"), mutating=False)


class MemberOut(BaseModel):
    id: UUID
    name: str


class SourceOut(MemberOut):
    key: str
    lifecycle: str


class Freshness(BaseModel):
    last_loaded_at: datetime | None
    last_snapshot_id: int | None
    stale: bool


class DatasetOut(ColumnsOut):
    id: UUID
    space: str
    name: str
    full_name: str
    label: str
    description: str
    row_meaning: str
    kind: Literal["api"]
    storage: None = None
    origin: Literal["endpoint"]
    source: SourceOut | None
    primary_key: list[str]
    required_filters: list[str]
    api_only: bool
    owner: MemberOut
    row_estimate: int | None
    large_table: bool
    freshness: Freshness
    quality_status: Literal["ok", "warn", "failed", "unknown"]
    schema_drift: dict[str, Any] | None
    upstream_deleted: bool
    my_actions: list[str]
    created_at: datetime
    updated_at: datetime


async def _context(
    tx: Tx, principal: Principal, id: UUID, *, manage: bool
) -> tuple[Snapshot, DatasetSpec, Decision, frozenset[str]]:
    await _active(tx, principal)
    if manage:
        await tx.fetchval("SELECT id FROM df.tenants WHERE id=$1 FOR UPDATE", principal.tenant_id)
    snapshot = await load_snapshot_tx(tx, principal.tenant_id, principal.user_id, "web")
    rows = await tx.fetch("SELECT role_key,features FROM df.feature_grants")
    p = snapshot.principal
    features = expand_features(
        p.account_role,
        (f for r in rows if r["role_key"] in p.roles | {p.account_role} for f in r["features"]),
        (f for r in rows for f in r["features"]),
    )
    if manage and ("df.dataset.manage" not in features or not principal.has("df.dataset.manage")):
        raise SourceConflict("permission_denied")
    ds = next((d for d in snapshot.datasets if d.id == id and d.kind == "api"), None)
    if ds is None:
        raise SourceConflict("dataset_not_found")
    now = await tx.fetchval("SELECT clock_timestamp()")
    decision = decide(p, ds, "manage" if manage else "discover", snapshot.grants, now)
    if not decision.discoverable or (manage and not decision.allowed and p.account_role != "owner"):
        raise SourceConflict("dataset_not_found")
    return snapshot, ds, decision, features


async def _data(tx: Tx, id: UUID) -> Row:
    row = await tx.fetchrow(
        """SELECT d.*,d.physical::text,d.schema_drift::text,s.id AS sid,s.name AS sname,
           s.key AS skey,s.lifecycle,s.config::text,s.config_version,s.connectivity_config_version,
           s.connectivity_status,m.name AS owner_name
          FROM df.datasets d JOIN df.sources s ON s.id=d.source_id AND s.tenant_id=d.tenant_id
          LEFT JOIN df.org_members m ON m.id=d.owner_id AND m.tenant_id=d.tenant_id
          WHERE d.id=$1 AND d.kind='api' FOR SHARE OF d,s""",
        id,
    )
    if row is None:
        raise SourceConflict("dataset_not_found")
    return row


def _ready(row: Row) -> tuple[dict[str, Any], str]:
    if (
        row["lifecycle"] != "enabled"
        or row["connectivity_status"] != "ok"
        or row["config_version"] != row["connectivity_config_version"]
    ):
        raise SourceConflict("source_state_invalid")
    spec = json.loads(row["config"])
    validate_spec(spec)
    endpoint = json.loads(row["physical"]).get("endpoint")
    if not isinstance(endpoint, str) or not any(
        ep["key"] == endpoint and ep.get("as_dataset", True) and ep.get("fields")
        for ep in spec.get("read_endpoints", [])
    ):
        raise SourceConflict("source_state_invalid")
    return spec, endpoint


async def _columns(tx: Tx, id: UUID, decision: Decision) -> list[ColumnOut]:
    rows = await tx.fetch(
        "SELECT * FROM df.dataset_columns WHERE dataset_id=$1 ORDER BY ordinal,id", id
    )
    output = []
    for c in rows:
        rule = decision.cols.get(c["id"], ColumnRule.HIDDEN)
        if rule == ColumnRule.HIDDEN or c["removed_at"] is not None or c["is_system"]:
            continue
        output.append(
            ColumnOut(
                **{
                    k: c[k]
                    for k in (
                        "id",
                        "name",
                        "label",
                        "logical_type",
                        "engine_type",
                        "nullable",
                        "semantic_type",
                        "sensitivity",
                        "sensitivity_pending",
                        "sensitivity_auto_raised",
                        "mask_fn",
                        "description",
                        "is_system",
                        "suspected_credential",
                        "deprecated",
                    )
                },
                removed=False,
                my_rule="visible" if rule == ColumnRule.VISIBLE else "mask",
            )
        )
    return output


async def _view(tx: Tx, principal: Principal, id: UUID) -> DatasetOut:
    snapshot, ds, decision, _ = await _context(tx, principal, id, manage=False)
    row = await _data(tx, id)
    now = await tx.fetchval("SELECT clock_timestamp()")
    actions = [
        a
        for a in ("discover", "query", "export", "manage")
        if decide(snapshot.principal, ds, a, snapshot.grants, now).allowed
    ]
    stale = (
        row["lifecycle"] != "enabled"
        or row["connectivity_config_version"] != row["config_version"]
        or json.loads(row["physical"]).get("config_version") != row["config_version"]
    )
    visible = await _columns(tx, id, decision)
    names = {c.name for c in visible}
    query = decide(snapshot.principal, ds, "query", snapshot.grants, now)
    estimate = (
        row["row_estimate"]
        if query.allowed and isinstance(query.rows, exp.Boolean) and query.rows.this is True
        else None
    )
    source_allowed = decide_resource(
        snapshot.principal, "source", str(row["sid"]), "discover", snapshot.grants, now
    )
    return DatasetOut(
        **{
            k: row[k]
            for k in (
                "id",
                "space",
                "name",
                "label",
                "description",
                "row_meaning",
                "kind",
                "storage",
                "origin",
                "quality_status",
                "upstream_deleted",
                "created_at",
                "updated_at",
            )
        },
        full_name=f"{row['space']}.{row['name']}",
        primary_key=[k for k in row["primary_key"] if k in names],
        required_filters=[k for k in row["required_filters"] if k in names],
        row_estimate=estimate,
        source=(
            SourceOut(id=row["sid"], key=row["skey"], name=row["sname"], lifecycle=row["lifecycle"])
            if source_allowed
            else None
        ),
        api_only=True,
        owner=MemberOut(id=row["owner_id"], name=row["owner_name"] or ""),
        large_table=(estimate or 0) > 5_000_000,
        freshness=Freshness(
            last_loaded_at=row["last_loaded_at"],
            last_snapshot_id=row["last_snapshot_id"],
            stale=stale,
        ),
        schema_drift=safe_drift(
            row["schema_drift"],
            ds,
            decision,
            decide(snapshot.principal, ds, "manage", snapshot.grants, now),
            active_names=names,
        ),
        my_actions=actions,
        columns=visible,
        source_config_version=row["config_version"],
    )


class DatasetReview:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def refresh(self, principal: Principal, id: UUID) -> DatasetOut:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await _context(tx, principal, id, manage=True)
            row = await _data(tx, id)
            spec, endpoint = _ready(row)
            await register_endpoints(
                tx,
                principal.tenant_id,
                row["sid"],
                principal.user_id,
                {"config_version": row["config_version"], "key": row["skey"]},
                spec,
                only_endpoint=endpoint,
            )
            return await _view(tx, principal, id)

    async def view(self, principal: Principal, id: UUID) -> DatasetOut:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            return await _view(tx, principal, id)

    async def update(self, principal: Principal, id: UUID, body: ColumnsBody) -> ColumnsOut:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            snapshot, ds, decision, features = await _context(tx, principal, id, manage=True)
            row = await _data(tx, id)
            spec, endpoint = _ready(row)
            if (
                body.source_config_version != row["config_version"]
                or row["upstream_deleted"]
                or row["schema_drift"] is not None
                or json.loads(row["physical"])
                != endpoint_binding(spec, row["config_version"], endpoint)
            ):
                raise SourceConflict("source_state_invalid")
            await apply_columns(
                tx,
                principal,
                id,
                snapshot,
                ds,
                decision,
                features,
                body.columns,
                body.source_config_version,
            )
            result = await _view(tx, principal, id)
            return ColumnsOut(
                columns=result.columns, source_config_version=result.source_config_version
            )


def _error(exc: SourceConflict | PolicyError) -> ApiError:
    code = str(exc)
    return ApiError(code if code in ERROR_STATUS else "permission_denied")


@page_route(router, "GET", "/datasets/{id}", spec=_READ, response_model=DatasetDetail)
async def get_dataset(request: Request, id: UUID) -> DatasetDetail:
    try:
        return await CatalogRead(request.app.state.db).detail(current_principal(request), id)
    except (SourceConflict, PolicyError) as exc:
        raise _error(exc) from None


@page_route(
    router,
    "POST",
    "/datasets/{id}/refresh",
    spec=_MANAGE,
    response_model=DatasetOut | DirectRefreshOut,
)
async def refresh_dataset(
    request: Request, id: UUID, body: DirectRefreshBody | None = None
) -> DatasetOut | DirectRefreshOut:
    try:
        if body is not None:
            return await CatalogRefresh(request.app.state.db).refresh(
                current_principal(request), id, body
            )
        return await DatasetReview(request.app.state.db).refresh(current_principal(request), id)
    except (SourceConflict, PolicyError) as exc:
        raise _error(exc) from None


@page_route(router, "PATCH", "/datasets/{id}", spec=_MANAGE, response_model=DatasetDetail)
async def patch_dataset(request: Request, id: UUID, body: DatasetPatch) -> DatasetDetail:
    try:
        return await CatalogMutation(
            request.app.state.db, Path(request.app.state.settings.data_dir)
        ).patch(current_principal(request), id, body)
    except (SourceConflict, PolicyError) as exc:
        raise _error(exc) from None


@page_route(
    router, "DELETE", "/datasets/{id}", spec=_MANAGE, status_code=204, response_class=Response
)
async def delete_dataset(request: Request, id: UUID, body: DatasetDeleteBody) -> Response:
    try:
        await CatalogDelete(request.app.state.db).delete(
            current_principal(request), id, body, request_id=UUID(request.state.request_id)
        )
    except DatasetInUse as exc:
        raise ApiError("dataset_in_use", details=exc.details) from None
    except (SourceConflict, PolicyError) as exc:
        raise _error(exc) from None
    return Response(status_code=204)


@page_route(
    router,
    "PATCH",
    "/datasets/{id}/columns",
    spec=_MANAGE,
    response_model=ColumnsOut | RegisteredColumnsOut,
)
async def update_columns(
    request: Request, id: UUID, body: ColumnsBody | RegisteredColumnsBody
) -> ColumnsOut | RegisteredColumnsOut:
    try:
        if isinstance(body, RegisteredColumnsBody):
            return await CatalogMutation(
                request.app.state.db, Path(request.app.state.settings.data_dir)
            ).update_columns(current_principal(request), id, body)
        return await DatasetReview(request.app.state.db).update(
            current_principal(request), id, body
        )
    except (SourceConflict, PolicyError) as exc:
        raise _error(exc) from None
