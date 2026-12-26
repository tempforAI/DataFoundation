"""Explicit retirement of dependency-free direct table metadata.

No native connection, customer table DDL, file deletion or history mutation
is ever reachable here. The current tenant lock serializes policy and all
implemented dependency writers; the dataset row lock blocks FK references.
"""

from __future__ import annotations

from datetime import datetime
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

from datafoundation.audit.oplog import Actor, record
from datafoundation.connect.catalog_dependencies import dependencies, visible_dependencies
from datafoundation.connect.catalog_mutations import RegisteredVersion
from datafoundation.connect.catalog_read import _current_features
from datafoundation.connect.catalog_retire_guard import can_retire
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.service import _active
from datafoundation.policy.decision import PolicyError, decide
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Database
from datafoundation.store.errors import ForeignKeyViolation
from datafoundation.tenancy.principal import Principal


class DatasetDeleteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: StrictBool
    if_updated_at: AwareDatetime
    policy_version: StrictInt = Field(ge=0)

    @field_validator("if_updated_at", mode="before")
    @classmethod
    def _timestamp(cls, value: object) -> object:
        return RegisteredVersion._timestamp(value)


class DatasetInUse(SourceConflict):
    def __init__(self, details: list[dict[str, str | None]]) -> None:
        super().__init__("dataset_in_use")
        self.details = details


class CatalogDelete:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def delete(
        self,
        principal: Principal,
        id: UUID,
        body: DatasetDeleteBody,
        *,
        request_id: UUID | None = None,
    ) -> None:
        if not body.confirm:
            raise SourceConflict("validation_failed")
        try:
            async with self.db.in_tenant(principal.tenant_id) as tx:
                await _active(tx, principal)
                await tx.fetchval(
                    "SELECT id FROM df.tenants WHERE id=$1 FOR UPDATE", principal.tenant_id
                )
                snapshot = await load_snapshot_tx(tx, principal.tenant_id, principal.user_id, "web")
                feature = "df.dataset.manage" in await _current_features(tx, snapshot, principal)
                if not feature:
                    raise SourceConflict("permission_denied")
                ds = next((entry for entry in snapshot.datasets if entry.id == id), None)
                if ds is None:
                    raise SourceConflict("dataset_not_found")
                now = await tx.fetchval("SELECT clock_timestamp()")
                discover = decide(snapshot.principal, ds, "discover", snapshot.grants, now)
                manage = decide(snapshot.principal, ds, "manage", snapshot.grants, now)
                if not discover.discoverable:
                    raise SourceConflict("dataset_not_found")
                row = await tx.fetchrow(
                    """SELECT *,physical::text FROM df.datasets
                    WHERE tenant_id=$1 AND id=$2 FOR UPDATE""",
                    principal.tenant_id,
                    id,
                )
                if row is None:
                    raise SourceConflict("dataset_not_found")
                if not await can_retire(
                    tx, snapshot, row, discover, manage, feature_granted=feature
                ):
                    # A valid manager of unsupported storage receives a stable
                    # conservative conflict; a hidden retire-only caller gets no
                    # source/structure details.
                    if manage.allowed:
                        raise SourceConflict("source_state_invalid")
                    raise SourceConflict("permission_denied")
                updated_at: datetime = row["updated_at"]
                if (
                    updated_at != body.if_updated_at
                    or snapshot.principal.policy_version != body.policy_version
                ):
                    raise SourceConflict("version_conflict")
                refs = await dependencies(tx, principal.tenant_id, row)
                if refs:
                    raise DatasetInUse(await visible_dependencies(tx, snapshot, refs))
                # Remove only the edge created by this registration and exactly
                # dataset-scoped grants; generic grants remain, with no new ID.
                await tx.execute(
                    """DELETE FROM df.lineage_edges WHERE tenant_id=$1 AND
                    from_type='source' AND from_id=$2::uuid::text AND to_type='dataset'
                    AND to_id=$3::uuid::text AND via_type='registration'
                    AND via_id=$3::uuid::text""",
                    principal.tenant_id,
                    row["source_id"],
                    id,
                )
                await tx.execute(
                    """DELETE FROM df.grants WHERE tenant_id=$1 AND resource_type='dataset'
                    AND resource_ref=$2::uuid::text""",
                    principal.tenant_id,
                    id,
                )
                removed = await tx.fetchval(
                    """DELETE FROM df.datasets WHERE tenant_id=$1 AND id=$2 RETURNING id""",
                    principal.tenant_id,
                    id,
                )
                if removed != id:
                    raise SourceConflict("dataset_not_found")
                # The verified sole metadata-child cascade removes old column UUIDs.
                # All history and source records remain untouched.
                await tx.execute(
                    "UPDATE df.tenants SET policy_version=policy_version+1 WHERE id=$1",
                    principal.tenant_id,
                )
                await record(
                    tx,
                    tenant_id=principal.tenant_id,
                    actor=Actor("member", str(principal.user_id), principal.name),
                    action="dataset.delete",
                    target_type="dataset",
                    target_id=str(id),
                    detail={"metadata_only": True, "retired_identity": not manage.allowed},
                    request_id=request_id,
                )
        except PolicyError:
            raise SourceConflict("permission_denied") from None
        except ForeignKeyViolation:
            # PostgreSQL still supplies the final FK boundary if a conflicting
            # writer beats inventory. The entire transaction is rolled back.
            raise DatasetInUse(
                [{"kind": "dependency", "id": None, "name": None, "effect": "blocked"}]
            ) from None
