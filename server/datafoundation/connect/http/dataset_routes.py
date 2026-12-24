"""Trusted API dataset columns/review and refresh routes (12 §3.4)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from datafoundation.api.error_codes import ERROR_STATUS
from datafoundation.api.errors import ApiError
from datafoundation.api.routes import RouteSpec, current_principal, page_route
from datafoundation.audit.oplog import Actor, record
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.service import _active
from datafoundation.policy.decision import ColumnRule, DatasetSpec, Decision, PolicyError, decide
from datafoundation.policy.repository import Snapshot, load_snapshot_tx
from datafoundation.store import Database, Row, Tx
from datafoundation.tenancy.features import expand_features
from datafoundation.tenancy.principal import Principal

from .datasets import endpoint_binding, register_endpoints
from .spec import validate_spec

router = APIRouter(prefix="/api/v1")
_MANAGE = RouteSpec(feature="df.dataset.manage", resource=("dataset", "manage"), mutating=True)
_READ = RouteSpec(resource=("dataset", "discover"), mutating=False)
_SENSITIVITY = {"public": 0, "internal": 1, "masked": 2, "secret": 3}
Sensitivity = Literal["public", "internal", "masked", "secret"]
Semantic = Literal[
    "money",
    "quantity",
    "percent",
    "duration",
    "time",
    "level",
    "category",
    "person",
    "org",
    "place",
    "code",
    "name",
    "phone",
    "email",
    "id_card",
    "bank",
    "text",
    "file",
]
Mask = Literal[
    "mask_phone",
    "mask_email",
    "mask_id",
    "mask_bank",
    "mask_name",
    "mask_address",
    "mask_money_band",
    "mask_year",
    "mask_text",
    "mask_null",
]


class ColumnChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=63)
    label: str | None = Field(default=None, max_length=50)
    description: str | None = Field(default=None, max_length=500)
    semantic_type: Semantic | None = None
    sensitivity: Sensitivity | None = None
    mask_fn: Mask | None = None
    confirm_sensitivity: StrictBool = False


class ColumnsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    columns: list[ColumnChange] = Field(min_length=1, max_length=500)
    # A displayed version is required for a classification approval. Without it,
    # a stale confirmation could approve a freshly replaced endpoint instead.
    source_config_version: StrictInt = Field(ge=1)


class ColumnOut(BaseModel):
    id: UUID
    name: str
    label: str
    logical_type: str
    engine_type: str
    nullable: bool
    semantic_type: Semantic | None
    sensitivity: Sensitivity
    sensitivity_pending: bool
    sensitivity_auto_raised: bool
    mask_fn: Mask | None
    description: str
    is_system: bool
    suspected_credential: bool
    deprecated: bool
    removed: bool
    my_rule: Literal["visible", "mask"]


class ColumnsOut(BaseModel):
    columns: list[ColumnOut]
    source_config_version: int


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
    source: SourceOut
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
                "primary_key",
                "required_filters",
                "row_estimate",
                "quality_status",
                "upstream_deleted",
                "created_at",
                "updated_at",
            )
        },
        full_name=f"{row['space']}.{row['name']}",
        source=SourceOut(
            id=row["sid"], key=row["skey"], name=row["sname"], lifecycle=row["lifecycle"]
        ),
        api_only=row["api_has_required_params"],
        owner=MemberOut(id=row["owner_id"], name=row["owner_name"] or ""),
        large_table=(row["row_estimate"] or 0) > 5_000_000,
        freshness=Freshness(
            last_loaded_at=row["last_loaded_at"],
            last_snapshot_id=row["last_snapshot_id"],
            stale=stale,
        ),
        schema_drift=json.loads(row["schema_drift"]) if row["schema_drift"] else None,
        my_actions=actions,
        columns=await _columns(tx, id, decision),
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
            if len({c.name for c in body.columns}) != len(body.columns):
                raise SourceConflict("validation_failed")
            columns = await tx.fetch(
                "SELECT * FROM df.dataset_columns WHERE dataset_id=$1 FOR UPDATE", id
            )
            current = {
                c["name"]: c for c in columns if c["removed_at"] is None and not c["is_system"]
            }
            now = await tx.fetchval("SELECT clock_timestamp()")
            own_query = decide(snapshot.principal, ds, "query", snapshot.grants, now)
            for patch in body.columns:
                c = current.get(patch.name)
                # No hidden column names, or metadata mutation beyond own manage grant.
                if c is None or decision.cols.get(c["id"], ColumnRule.HIDDEN) == ColumnRule.HIDDEN:
                    raise SourceConflict("validation_failed")
                changes = patch.model_dump(
                    exclude_unset=True, exclude={"name", "confirm_sensitivity"}
                )
                if any(
                    changes.get(k) is None
                    for k in ("label", "description", "sensitivity")
                    if k in changes
                ):
                    raise SourceConflict("validation_failed")
                sensitivity = str(changes.get("sensitivity", c["sensitivity"]))
                semantic = changes.get("semantic_type", c["semantic_type"])
                mask = changes.get("mask_fn", c["mask_fn"])
                if semantic in ("id_card", "bank") and sensitivity != "secret":
                    raise SourceConflict("validation_failed")
                lowering = _SENSITIVITY[sensitivity] < _SENSITIVITY[c["sensitivity"]]
                approval_widens = (
                    patch.confirm_sensitivity
                    and c["sensitivity_pending"]
                    and sensitivity in ("public", "internal")
                )
                if (lowering or approval_widens or mask != c["mask_fn"]) and (
                    "df.policy.manage" not in features
                    or not principal.has("df.policy.manage")
                    or own_query.cols.get(c["id"]) != ColumnRule.VISIBLE
                ):
                    raise SourceConflict("grant_exceeds_own")
                # A pending field must be affirmatively approved in the current version.
                if c["suspected_credential"] and (
                    patch.confirm_sensitivity and sensitivity != "secret"
                ):
                    raise SourceConflict("grant_exceeds_own")
                pending = c["sensitivity_pending"] and not patch.confirm_sensitivity
                await tx.execute(
                    """UPDATE df.dataset_columns SET label=$2,description=$3,semantic_type=$4,
                       sensitivity=$5,mask_fn=$6,sensitivity_pending=$7,updated_at=clock_timestamp()
                       WHERE id=$1""",
                    c["id"],
                    changes.get("label", c["label"]),
                    changes.get("description", c["description"]),
                    semantic,
                    sensitivity,
                    mask,
                    pending,
                )
                await record(
                    tx,
                    tenant_id=principal.tenant_id,
                    actor=Actor("member", str(principal.user_id), principal.name),
                    action="dataset.column.update",
                    target_type="dataset",
                    target_id=str(id),
                    detail={
                        "column_id": str(c["id"]),
                        "config_version": body.source_config_version,
                        "sensitivity": sensitivity,
                        "pending": pending,
                    },
                )
            await tx.execute(
                "UPDATE df.tenants SET policy_version=policy_version+1 WHERE id=$1",
                principal.tenant_id,
            )
            result = await _view(tx, principal, id)
            return ColumnsOut(
                columns=result.columns, source_config_version=result.source_config_version
            )


def _error(exc: SourceConflict | PolicyError) -> ApiError:
    code = str(exc)
    return ApiError(code if code in ERROR_STATUS else "permission_denied")


@page_route(router, "GET", "/datasets/{id}", spec=_READ, response_model=DatasetOut)
async def get_dataset(request: Request, id: UUID) -> DatasetOut:
    try:
        return await DatasetReview(request.app.state.db).view(current_principal(request), id)
    except (SourceConflict, PolicyError) as exc:
        raise _error(exc) from None


@page_route(router, "POST", "/datasets/{id}/refresh", spec=_MANAGE, response_model=DatasetOut)
async def refresh_dataset(request: Request, id: UUID) -> DatasetOut:
    try:
        return await DatasetReview(request.app.state.db).refresh(current_principal(request), id)
    except (SourceConflict, PolicyError) as exc:
        raise _error(exc) from None


@page_route(router, "PATCH", "/datasets/{id}/columns", spec=_MANAGE, response_model=ColumnsOut)
async def update_columns(request: Request, id: UUID, body: ColumnsBody) -> ColumnsOut:
    try:
        return await DatasetReview(request.app.state.db).update(
            current_principal(request), id, body
        )
    except (SourceConflict, PolicyError) as exc:
        raise _error(exc) from None
