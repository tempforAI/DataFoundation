"""Transactional catalog edits for already registered, version-bound datasets."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    field_validator,
)
from sqlglot import exp

from datafoundation.audit.oplog import Actor, record
from datafoundation.connect.catalog_read import CatalogRead, DatasetDetail, _current_features
from datafoundation.connect.direct_generation import (
    binding_identity,
    invalid_originals,
    original_discovery,
)
from datafoundation.connect.native_identity import parse_bound
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.service import _active
from datafoundation.engine import file_views
from datafoundation.engine.factory import EngineUnavailable
from datafoundation.policy.decision import ColumnRule, DatasetSpec, Decision, PolicyError, decide
from datafoundation.policy.repository import Snapshot, load_snapshot_tx
from datafoundation.store import Database, Row, Tx
from datafoundation.tenancy.principal import Principal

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


class RegisteredVersion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    if_updated_at: AwareDatetime
    policy_version: StrictInt = Field(ge=0)
    source_config_version: StrictInt | None = Field(default=None, ge=1)

    @field_validator("if_updated_at", mode="before")
    @classmethod
    def _timestamp(cls, value: object) -> object:
        if isinstance(value, datetime):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("timezone required")
            return value
        if not isinstance(value, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})", value
        ):
            raise ValueError("RFC3339 timestamp required")
        return value


class RegisteredColumnsBody(RegisteredVersion):
    columns: list[ColumnChange] = Field(min_length=1, max_length=500)


class RegisteredColumnsOut(BaseModel):
    columns: list[ColumnOut]
    updated_at: datetime
    policy_version: int | None
    source_config_version: int | None


class DatasetPatch(RegisteredVersion):
    name: str | None = Field(default=None, min_length=1, max_length=63)
    label: str | None = Field(default=None, max_length=50)
    description: str | None = Field(default=None, max_length=1000)
    row_meaning: str | None = Field(default=None, max_length=60)
    primary_key: list[str] | None = Field(default=None, max_length=100)
    required_filters: list[str] | None = Field(default=None, max_length=5)
    owner_id: UUID | None = None


def _all_rows(decision: Decision) -> bool:
    return (
        decision.allowed and isinstance(decision.rows, exp.Boolean) and decision.rows.this is True
    )


async def apply_columns(
    tx: Tx,
    principal: Principal,
    id: UUID,
    snapshot: Snapshot,
    ds: DatasetSpec,
    decision: Decision,
    features: frozenset[str],
    changes: list[ColumnChange],
    source_config_version: int | None,
    *,
    require_full_rows: bool = False,
) -> None:
    if len({c.name for c in changes}) != len(changes):
        raise SourceConflict("validation_failed")
    columns = await tx.fetch("SELECT * FROM df.dataset_columns WHERE dataset_id=$1 FOR UPDATE", id)
    current = {c["name"]: c for c in columns if c["removed_at"] is None and not c["is_system"]}
    now = await tx.fetchval("SELECT clock_timestamp()")
    own_query = decide(snapshot.principal, ds, "query", snapshot.grants, now)
    for patch in changes:
        c = current.get(patch.name)
        # No hidden column names, or metadata mutation beyond own manage grant.
        if c is None or decision.cols.get(c["id"], ColumnRule.HIDDEN) == ColumnRule.HIDDEN:
            raise SourceConflict("validation_failed")
        fields = patch.model_dump(exclude_unset=True, exclude={"name", "confirm_sensitivity"})
        if any(
            fields.get(k) is None for k in ("label", "description", "sensitivity") if k in fields
        ):
            raise SourceConflict("validation_failed")
        sensitivity = str(fields.get("sensitivity", c["sensitivity"]))
        semantic = fields.get("semantic_type", c["semantic_type"])
        mask = fields.get("mask_fn", c["mask_fn"])
        if (
            semantic in ("id_card", "bank") or c["semantic_type"] in ("id_card", "bank")
        ) and sensitivity != "secret":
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
            or (require_full_rows and not _all_rows(own_query))
        ):
            raise SourceConflict("grant_exceeds_own")
        # A pending field must be affirmatively approved in the current version.
        if c["suspected_credential"] and (
            (patch.confirm_sensitivity or lowering) and sensitivity != "secret"
        ):
            raise SourceConflict("grant_exceeds_own")
        pending = c["sensitivity_pending"] and not patch.confirm_sensitivity
        await tx.execute(
            """UPDATE df.dataset_columns SET label=$2,description=$3,semantic_type=$4,
               sensitivity=$5,mask_fn=$6,sensitivity_pending=$7,updated_at=clock_timestamp()
               WHERE id=$1""",
            c["id"],
            fields.get("label", c["label"]),
            fields.get("description", c["description"]),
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
                "config_version": source_config_version,
                "sensitivity": sensitivity,
                "pending": pending,
            },
        )
    await tx.execute("UPDATE df.datasets SET updated_at=clock_timestamp() WHERE id=$1", id)
    await tx.execute(
        "UPDATE df.tenants SET policy_version=policy_version+1 WHERE id=$1",
        principal.tenant_id,
    )


class CatalogMutation:
    def __init__(self, db: Database, root: Path) -> None:
        self.db, self.root = db, root

    async def _context(
        self,
        tx: Tx,
        principal: Principal,
        id: UUID,
        expected: DatasetPatch | RegisteredColumnsBody,
    ) -> tuple[Snapshot, DatasetSpec, Decision, frozenset[str], Row]:
        await _active(tx, principal)
        await tx.fetchval("SELECT id FROM df.tenants WHERE id=$1 FOR UPDATE", principal.tenant_id)
        try:
            snapshot = await load_snapshot_tx(tx, principal.tenant_id, principal.user_id, "web")
            features = await _current_features(tx, snapshot, principal)
            if "df.dataset.manage" not in features:
                raise SourceConflict("permission_denied")
            ds = next((d for d in snapshot.datasets if d.id == id), None)
            if ds is None:
                raise SourceConflict("dataset_not_found")
            now = await tx.fetchval("SELECT clock_timestamp()")
            discovery = decide(snapshot.principal, ds, "discover", snapshot.grants, now)
            manage = decide(snapshot.principal, ds, "manage", snapshot.grants, now)
            if not discovery.discoverable:
                raise SourceConflict("dataset_not_found")
            if not manage.allowed:
                raise SourceConflict("permission_denied")
            row = await tx.fetchrow(
                "SELECT *,physical::text FROM df.datasets WHERE id=$1 FOR UPDATE", id
            )
            if row is None:
                raise SourceConflict("dataset_not_found")
            if (
                row["updated_at"] != expected.if_updated_at
                or snapshot.principal.policy_version != expected.policy_version
            ):
                raise SourceConflict("version_conflict")
            if row["upstream_deleted"] or row["schema_drift"] is not None:
                raise SourceConflict("source_state_invalid")
            await self._binding(tx, principal, ds, row, expected.source_config_version)
            return snapshot, ds, manage, features, row
        except PolicyError:
            raise SourceConflict("permission_denied") from None

    async def _binding(
        self, tx: Tx, principal: Principal, ds: DatasetSpec, row: Row, version: int | None
    ) -> None:
        physical = json.loads(row["physical"])
        if ds.kind == "lake" and row["storage"] == "file_snapshot" and row["origin"] == "upload":
            if version is not None or row["source_id"] is not None or row["space"] != "raw":
                raise SourceConflict("source_state_invalid")
            file = await tx.fetchrow(
                """SELECT f.id,f.source_id FROM df.file_versions f JOIN df.sources s
                ON s.tenant_id=f.tenant_id AND s.id=f.source_id WHERE f.id::text=$1
                AND f.status='ready' AND s.type='file' FOR SHARE OF f,s""",
                physical.get("file_version_id"),
            )
            if file is None:
                raise SourceConflict("source_state_invalid")
            try:
                relative = file_views.relative_file(
                    principal.tenant_id, file["source_id"], file["id"], ds.name
                )
                if physical != {"file_version_id": str(file["id"]), "path": str(relative)}:
                    raise SourceConflict("source_state_invalid")
                file_views.inspect_file(self.root, relative)
            except (EngineUnavailable, TypeError, ValueError):
                raise SourceConflict("source_state_invalid") from None
            return
        if ds.kind == "federated" and row["origin"] == "table" and version is not None:
            bound = binding_identity(physical, version)
            original = original_discovery(physical, version)
            if bound is None or original is None:
                raise SourceConflict("source_state_invalid")
            if await invalid_originals(
                tx, principal.tenant_id, row["source_id"], version, {original}
            ):
                raise SourceConflict("source_state_invalid")
            found = await tx.fetchrow(
                """SELECT s.id,o.native_identity::text FROM df.sources s
                JOIN LATERAL (SELECT id,config_version,truncated FROM df.source_discoveries
                  WHERE source_id=s.id AND status='succeeded' ORDER BY seq DESC LIMIT 1) d ON true
                JOIN df.source_objects o ON o.discovery_id=d.id AND o.tenant_id=s.tenant_id
                WHERE s.id=$1 AND s.type='postgresql' AND s.lifecycle='enabled'
                  AND s.connectivity_status='ok' AND s.discovery_status='succeeded'
                  AND s.config_version=$2 AND s.connectivity_config_version=$2
                  AND d.config_version=$2 AND NOT d.truncated AND NOT o.hidden
                  AND o.schema_name=$3 AND o.object_name=$4 AND o.object_kind='table'
                  AND NOT EXISTS (SELECT 1 FROM df.dataset_columns c WHERE c.dataset_id=$5
                    AND c.removed_at IS NULL AND NOT c.is_system AND NOT EXISTS (
                    SELECT 1 FROM df.source_object_columns oc WHERE oc.object_id=o.id
                      AND oc.tenant_id=o.tenant_id
                      AND oc.name=coalesce(nullif(c.source_column,''),c.name)
                      AND oc.logical_type=c.logical_type))
                FOR SHARE OF s,o""",
                row["source_id"],
                version,
                physical["schema"],
                physical["table"],
                ds.id,
            )
            if found is None or parse_bound(found["native_identity"], version) != bound:
                raise SourceConflict("source_state_invalid")
            return
        raise SourceConflict("source_state_invalid")

    async def patch(self, principal: Principal, id: UUID, body: DatasetPatch) -> DatasetDetail:
        changes = body.model_fields_set - {
            "if_updated_at",
            "policy_version",
            "source_config_version",
        }
        if not changes or any(getattr(body, k) is None for k in changes):
            raise SourceConflict("validation_failed")
        async with self.db.in_tenant(principal.tenant_id) as tx:
            snapshot, ds, manage, _features, row = await self._context(tx, principal, id, body)
            # No backing table rename, ownership reassignment or unverified
            # key declaration. These require separate lineage/data proofs.
            if "name" in changes and body.name != row["name"]:
                raise SourceConflict("dataset_in_use")
            if ("owner_id" in changes and body.owner_id != row["owner_id"]) or (
                "primary_key" in changes and body.primary_key != list(row["primary_key"])
            ):
                raise SourceConflict("validation_failed")
            filters = list(row["required_filters"])
            if "required_filters" in changes:
                if body.required_filters is None:
                    raise SourceConflict("validation_failed")
                now = await tx.fetchval("SELECT clock_timestamp()")
                query = decide(snapshot.principal, ds, "query", snapshot.grants, now)
                # The requested columns affect every query: only a full-row
                # authorized current visible column may be used, never weaken
                # existing required conditions as a side effect of metadata.
                active_names = {
                    r["name"]
                    for r in await tx.fetch(
                        "SELECT name FROM df.dataset_columns WHERE dataset_id=$1 "
                        "AND removed_at IS NULL AND NOT is_system",
                        id,
                    )
                }
                visible = {
                    c.name
                    for c in ds.columns
                    if not c.removed
                    and not c.name.startswith("_df_")
                    and c.name in active_names
                    and manage.cols.get(c.id) == ColumnRule.VISIBLE
                    and query.cols.get(c.id) == ColumnRule.VISIBLE
                }
                if (
                    not _all_rows(query)
                    or len(set(body.required_filters)) != len(body.required_filters)
                    or not set(filters) <= set(body.required_filters) <= visible
                ):
                    raise SourceConflict("validation_failed")
                filters = body.required_filters
            mutable = {"label", "description", "row_meaning", "required_filters"}
            if not changes & mutable:
                raise SourceConflict("validation_failed")
            await tx.execute(
                """UPDATE df.datasets SET label=$2,description=$3,row_meaning=$4,
                required_filters=$5,updated_at=clock_timestamp() WHERE id=$1""",
                id,
                body.label if "label" in changes else row["label"],
                body.description if "description" in changes else row["description"],
                body.row_meaning if "row_meaning" in changes else row["row_meaning"],
                filters,
            )
            await record(
                tx,
                tenant_id=principal.tenant_id,
                actor=Actor("member", str(principal.user_id), principal.name),
                action="dataset.update",
                target_type="dataset",
                target_id=str(id),
                detail={"fields": sorted(changes & mutable), "policy_version": body.policy_version},
            )
            await tx.execute(
                "UPDATE df.tenants SET policy_version=policy_version+1 WHERE id=$1",
                principal.tenant_id,
            )
        return await CatalogRead(self.db).detail(principal, id)

    async def update_columns(
        self, principal: Principal, id: UUID, body: RegisteredColumnsBody
    ) -> RegisteredColumnsOut:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            snapshot, ds, decision, features, _ = await self._context(tx, principal, id, body)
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
                require_full_rows=True,
            )
        result = await CatalogRead(self.db).detail(principal, id)
        return RegisteredColumnsOut(
            columns=[ColumnOut.model_validate(c.model_dump()) for c in result.columns],
            updated_at=result.updated_at,
            policy_version=result.policy_version,
            source_config_version=result.source_config_version,
        )
