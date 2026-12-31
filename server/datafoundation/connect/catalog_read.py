"""Source-independent catalog projection with current discover and column rules."""

from __future__ import annotations

import json
import unicodedata
from dataclasses import replace
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel
from sqlglot import exp

from datafoundation.config import Settings
from datafoundation.connect.catalog_keywords import keyword_scores
from datafoundation.connect.catalog_retire_guard import can_retire
from datafoundation.connect.direct_generation import binding_identity
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.service import _active
from datafoundation.gateway.pg_publisher import collect_postgres_entries
from datafoundation.gateway.rewrite import GatewayError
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


class CatalogMember(BaseModel):
    id: UUID
    name: str


class CatalogSource(CatalogMember):
    key: str
    lifecycle: str


class CatalogFreshness(BaseModel):
    last_loaded_at: datetime | None
    last_snapshot_id: int | None
    stale: bool


class CatalogColumn(BaseModel):
    id: UUID
    name: str
    label: str
    logical_type: str
    engine_type: str
    nullable: bool
    semantic_type: str | None
    sensitivity: Literal["public", "internal", "masked", "secret"]
    sensitivity_pending: bool
    sensitivity_auto_raised: bool
    mask_fn: str | None
    description: str
    is_system: bool
    suspected_credential: bool
    deprecated: bool
    removed: bool
    my_rule: Literal["visible", "mask"]


class DatasetRead(BaseModel):
    id: UUID
    space: str
    name: str
    full_name: str
    label: str
    description: str
    row_meaning: str
    kind: Literal["federated", "lake", "api"]
    storage: Literal["ducklake", "file_snapshot"] | None
    origin: str
    source: CatalogSource | None
    primary_key: list[str]
    required_filters: list[str]
    api_only: bool
    owner: CatalogMember
    row_estimate: int | None
    large_table: bool
    freshness: CatalogFreshness
    quality_status: Literal["ok", "warn", "failed", "unknown"]
    schema_drift: dict[str, Any] | None
    upstream_deleted: bool
    my_actions: list[str]
    created_at: datetime
    updated_at: datetime


class DatasetDetail(DatasetRead):
    columns: list[CatalogColumn]
    policy_version: int | None = None
    source_config_version: int | None = None


class DatasetList(BaseModel):
    items: list[DatasetRead]
    total: int


class TreeDataset(BaseModel):
    id: UUID
    name: str
    label: str
    kind: str
    queryable: bool
    api_only: bool


class SpaceNode(BaseModel):
    key: str
    label: str
    kind: str
    datasets: list[TreeDataset]


class TreeOut(BaseModel):
    spaces: list[SpaceNode]


class SearchItem(BaseModel):
    kind: Literal["dataset", "action"]
    id: UUID
    name: str
    label: str
    description: str
    score: float


class SearchOut(BaseModel):
    items: list[SearchItem]
    total: int


def _normalize(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def _score(query: str, *values: str) -> float:
    needle = _normalize(query)
    if not needle:
        return 1.0
    words = _normalize(" ".join(values))
    if any(_normalize(v) == needle for v in values):
        return 1.0
    if needle in words:
        return 0.8
    # Small bounded deterministic overlap, never embeds private values.
    pairs = {needle[i : i + 2] for i in range(len(needle) - 1)}
    if not pairs:
        return 0.0
    count = sum(pair in words for pair in pairs)
    return round(0.5 * count / len(pairs), 5) if count else 0.0


async def _current_features(tx: Tx, snapshot: Snapshot, principal: Principal) -> frozenset[str]:
    p = snapshot.principal
    roles = p.roles | {p.account_role}
    rows = await tx.fetch("SELECT role_key,features FROM df.feature_grants")
    features = expand_features(
        p.account_role,
        (f for r in rows if r["role_key"] in roles for f in r["features"]),
        (f for r in rows for f in r["features"]),
    )
    return frozenset(f for f in features if principal.has(f))


async def _snapshot(tx: Tx, principal: Principal, *, feature: bool) -> Snapshot:
    await _active(tx, principal)
    try:
        snapshot = await load_snapshot_tx(tx, principal.tenant_id, principal.user_id, "web")
        if feature and "df.catalog.view" not in await _current_features(tx, snapshot, principal):
            raise SourceConflict("permission_denied")
        return snapshot
    except PolicyError:
        raise SourceConflict("permission_denied") from None


_ROWS = """SELECT d.id,d.space,d.name,d.label,d.description,d.row_meaning,d.kind,d.storage,d.origin,
d.source_id,d.primary_key,d.required_filters,d.api_has_required_params,d.owner_id,d.row_estimate,
d.schema_drift::text,d.upstream_deleted,d.last_loaded_at,d.last_snapshot_id,d.quality_status,
d.created_at,d.updated_at,d.physical::text,
ARRAY(SELECT c.name FROM df.dataset_columns c WHERE c.tenant_id=d.tenant_id
    AND c.dataset_id=d.id AND c.removed_at IS NULL AND NOT c.is_system) AS active_catalog_columns,
s.name AS source_name,s.key AS source_key,s.lifecycle AS source_lifecycle,s.config_version,
s.connectivity_config_version,s.discovery_status,m.name AS owner_name,v.status AS file_status
FROM df.datasets d
LEFT JOIN df.sources s ON s.tenant_id=d.tenant_id AND s.id=d.source_id
LEFT JOIN df.org_members m ON m.tenant_id=d.tenant_id AND m.id=d.owner_id
LEFT JOIN df.file_versions v ON v.tenant_id=d.tenant_id
    AND v.id::text=d.physical->>'file_version_id'
WHERE ($1::uuid IS NULL OR d.id=$1)
"""


def _metadata_only(ds: DatasetSpec) -> bool:
    # Current execution policy requires an actual native mapping for active
    # system columns. The catalog may display independently authorized
    # business metadata without claiming that the full shape is executable.
    return any(c.is_system and not c.removed for c in ds.columns)


def _decisions(snapshot: Snapshot, ds: DatasetSpec, now: datetime) -> dict[str, Decision]:
    actions = ("discover", "query", "export", "write", "manage")
    if not _metadata_only(ds):
        return {
            action: decide(snapshot.principal, ds, action, snapshot.grants, now)
            for action in actions
        }
    if len({c.id for c in ds.columns}) != len(ds.columns):
        raise PolicyError("duplicate column id")
    system_ids = {str(c.id) for c in ds.columns if c.is_system and not c.removed}
    # Private metadata-only clone. Retain hidden business columns and every
    # removed tombstone so current grants/row predicates keep their semantics.
    # Never return this clone or its decisions as query/retirement evidence.
    projected = replace(
        ds,
        columns=tuple(c for c in ds.columns if c.removed or not c.is_system),
        native_system_identity=None,
    )
    decisions = {}
    for action in actions:
        try:
            decision = decide(snapshot.principal, projected, action, snapshot.grants, now)
            # Exact currently selected grants, not blanket suppression of
            # unrelated subjects, expired grants or other actions.
            if any(
                g.id in decision.grants and system_ids.intersection(g.column_rules)
                for g in snapshot.grants
            ):
                raise PolicyError("metadata system reference unavailable")
        except PolicyError:
            # An active system reference in a row predicate is now absent.
            # Do not omit the predicate or use its grant to widen metadata.
            decision = Decision(False, False, exp.false(), {}, reason="metadata_policy_unavailable")
        decisions[action] = decision
    return decisions


def _visible_names(ds: DatasetSpec, decision: Decision) -> set[str]:
    return {
        c.name
        for c in ds.columns
        if not c.removed
        and not c.is_system
        and not c.name.startswith("_df_")
        and decision.cols.get(c.id, ColumnRule.HIDDEN) != ColumnRule.HIDDEN
    }


def safe_drift(
    raw: object,
    ds: DatasetSpec,
    discover: Decision,
    manage: Decision,
    *,
    active_names: set[str] | None = None,
) -> dict[str, Any] | None:
    """Never disclose hidden/removed identifiers or hidden column counts."""
    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {"reason": "schema_changed"}
    if not isinstance(raw, dict):
        return {"reason": "schema_changed"}
    if not manage.allowed:
        return {"reason": "schema_changed"}
    reason = raw.get("reason")
    out = {
        "reason": reason
        if reason in ("source_schema_changed", "http_endpoint_removed", "http_fields_not_declared")
        else "schema_changed"
    }
    names = {
        str(c.id): c.name
        for c in ds.columns
        if not c.removed
        and not c.is_system
        and not c.name.startswith("_df_")
        and (active_names is None or c.name in active_names)
        and discover.cols.get(c.id, ColumnRule.HIDDEN) != ColumnRule.HIDDEN
        and manage.cols.get(c.id, ColumnRule.HIDDEN) != ColumnRule.HIDDEN
    }
    changed = raw.get("changed_type_column_ids")
    if isinstance(changed, list):
        visible = sorted({names[id] for id in changed if isinstance(id, str) and id in names})
        if visible:
            # No raw physical types, comments, deleted IDs, added/hidden counts.
            out["visible_changed_columns"] = visible
    return out


def _read(
    row: Row, ds: DatasetSpec, decisions: dict[str, Decision], snapshot: Snapshot, now: datetime
) -> DatasetRead:
    discover = decisions["discover"]
    query = decisions["query"]
    active_names = set(row["active_catalog_columns"])
    visible = _visible_names(ds, discover) & active_names
    source = None
    if row["source_id"] is not None and decide_resource(
        snapshot.principal, "source", str(row["source_id"]), "discover", snapshot.grants, now
    ):
        if row["source_name"] is not None and row["source_lifecycle"] != "deleted":
            source = CatalogSource(
                id=row["source_id"],
                name=row["source_name"],
                key=row["source_key"],
                lifecycle=row["source_lifecycle"],
            )
    stale = row["upstream_deleted"] or (
        row["source_id"] is not None
        and (
            row["source_lifecycle"] != "enabled"
            or row["config_version"] != row["connectivity_config_version"]
        )
    )
    if row["kind"] in ("api", "federated"):
        physical = json.loads(row["physical"])
        if physical.get("config_version") != row["config_version"]:
            stale = True
        if row["kind"] == "federated" and (
            row["discovery_status"] != "succeeded"
            or row["schema_drift"] is not None
            or row["config_version"] is None
            or binding_identity(physical, row["config_version"]) is None
        ):
            stale = True
    # Metadata statistics can otherwise reveal unauthorized rows.
    estimate = (
        row["row_estimate"]
        if query.allowed and isinstance(query.rows, exp.Boolean) and query.rows.this is True
        else None
    )
    # The file-snapshot UI uses a non-null row estimate as one admission
    # hint. This optional statistic cannot establish an executable file
    # shape when metadata is projected. Preserve grant labels and real
    # freshness/source state; ordinary federated statistics are unchanged.
    if _metadata_only(ds) and row["kind"] == "lake" and row["storage"] == "file_snapshot":
        estimate = None
    drift = safe_drift(
        row["schema_drift"], ds, discover, decisions["manage"], active_names=active_names
    )
    return DatasetRead(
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
        source=source,
        primary_key=[k for k in row["primary_key"] if k in visible],
        required_filters=[k for k in row["required_filters"] if k in visible],
        api_only=row["kind"] == "api",
        owner=CatalogMember(id=row["owner_id"], name=row["owner_name"] or ""),
        row_estimate=estimate,
        large_table=(estimate or 0) > 5_000_000,
        freshness=CatalogFreshness(
            last_loaded_at=row["last_loaded_at"],
            last_snapshot_id=row["last_snapshot_id"],
            stale=stale,
        ),
        schema_drift=drift,
        my_actions=[a for a, d in decisions.items() if d.allowed],
    )


class CatalogRead:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def _datasets(
        self, tx: Tx, snapshot: Snapshot, principal: Principal, id: UUID | None = None
    ) -> list[tuple[Row, DatasetSpec, dict[str, Decision], DatasetRead]]:
        now = await tx.fetchval("SELECT clock_timestamp()")
        by_id = {d.id: d for d in snapshot.datasets}
        can_manage = "df.dataset.manage" in await _current_features(tx, snapshot, principal)
        rows = await tx.fetch(_ROWS + " ORDER BY d.id LIMIT 5001 FOR SHARE OF d", id)
        if len(rows) > 5000:
            raise SourceConflict("source_state_invalid")
        output = []
        for row in rows:
            ds = by_id.get(row["id"])
            if ds is None:
                continue
            decisions = _decisions(snapshot, ds, now)
            if not can_manage:
                decisions["manage"] = replace(decisions["manage"], allowed=False)
            if not decisions["discover"].discoverable:
                continue
            output.append((row, ds, decisions, _read(row, ds, decisions, snapshot, now)))
        return output

    async def detail(self, principal: Principal, id: UUID) -> DatasetDetail:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            snapshot = await _snapshot(tx, principal, feature=False)
            rows = await self._datasets(tx, snapshot, principal, id)
            if not rows:
                raise SourceConflict("dataset_not_found")
            row, ds, decisions, item = rows[0]
            policy = decisions["discover"]
            columns = await tx.fetch(
                """SELECT id,name,label,logical_type,engine_type,nullable,semantic_type,sensitivity,
                sensitivity_pending,sensitivity_auto_raised,mask_fn,description,is_system,suspected_credential,
                deprecated,removed_at FROM df.dataset_columns WHERE dataset_id=$1
                ORDER BY ordinal,id""",
                id,
            )
            visible = []
            for c in columns:
                rule = policy.cols.get(c["id"], ColumnRule.HIDDEN)
                if rule == ColumnRule.HIDDEN or c["is_system"] or c["removed_at"] is not None:
                    continue
                visible.append(
                    CatalogColumn(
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
            retire = not _metadata_only(ds) and await can_retire(
                tx,
                snapshot,
                row,
                decisions["discover"],
                decisions["manage"],
                feature_granted="df.dataset.manage"
                in await _current_features(tx, snapshot, principal),
            )
            if retire:
                item.my_actions.append("retire")
            return DatasetDetail(
                **item.model_dump(),
                columns=visible,
                policy_version=snapshot.principal.policy_version
                if decisions["manage"].allowed or retire
                else None,
                source_config_version=(
                    row["config_version"]
                    if item.source is not None or decisions["manage"].allowed
                    else None
                ),
            )

    async def list(
        self,
        principal: Principal,
        *,
        space: str | None = None,
        kind: str | None = None,
        q: str = "",
        quality_status: str | None = None,
        owner_id: UUID | None = None,
        limit: int = 50,
        offset: int = 0,
        sort: str = "full_name",
        stale: bool | None = None,
    ) -> DatasetList:
        if (
            not 1 <= limit <= 200
            or offset < 0
            or len(q) > 200
            or sort not in ("full_name", "-updated_at")
        ):
            raise SourceConflict("validation_failed")
        async with self.db.in_tenant(principal.tenant_id) as tx:
            snapshot = await _snapshot(tx, principal, feature=True)
            all_rows = await self._datasets(tx, snapshot, principal)
            items = [
                v
                for _, _, _, v in all_rows
                if (space is None or v.space == space)
                and (kind is None or v.kind == kind)
                and (quality_status is None or v.quality_status == quality_status)
                and (owner_id is None or v.owner.id == owner_id)
                and (stale is None or v.freshness.stale is stale)
                and _score(q, v.full_name, v.label, v.description) > 0
            ]
            items.sort(
                key=(lambda v: (v.full_name, str(v.id)))
                if sort == "full_name"
                else (lambda v: (-v.updated_at.timestamp(), str(v.id)))
            )
            return DatasetList(items=items[offset : offset + limit], total=len(items))

    async def tree(
        self, principal: Principal, *, postgres_settings: Settings | None = None
    ) -> TreeOut:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            snapshot = await _snapshot(tx, principal, feature=True)
            rows = await self._datasets(tx, snapshot, principal)
            mounted_postgres: frozenset[str] = frozenset()
            if postgres_settings is not None:
                # The caller has a real live reserved runtime. This checks only
                # current trusted metadata, not source reachability or permission
                # to send an arbitrary query; execution rechecks before release.
                try:
                    candidates, _ = await collect_postgres_entries(
                        tx, principal.tenant_id, snapshot, postgres_settings
                    )
                    mounted_postgres = frozenset(candidates)
                except GatewayError:
                    # Never turn a budget/catalog failure into a true capability.
                    pass
            spaces: dict[str, SpaceNode] = {}
            for row, ds, decisions, item in sorted(rows, key=lambda pair: pair[3].full_name):
                node = spaces.setdefault(
                    item.space,
                    SpaceNode(
                        key=item.space,
                        label=item.source.name if item.source else item.space,
                        kind="lake" if item.kind == "lake" else "source",
                        datasets=[],
                    ),
                )
                # Present actual currently supported SQL surface, not merely a
                # policy grant to an unimplemented attach/pull path.
                queryable = (
                    not _metadata_only(ds)
                    and decisions["query"].allowed
                    and (
                        (
                            row["kind"] == "lake"
                            and row["storage"] == "file_snapshot"
                            and row["file_status"] == "ready"
                            and bool(json.loads(row["physical"]).get("path"))
                        )
                        or (
                            row["kind"] == "federated"
                            and not item.freshness.stale
                            and item.full_name in mounted_postgres
                        )
                    )
                )
                node.datasets.append(
                    TreeDataset(
                        id=item.id,
                        name=item.name,
                        label=item.label,
                        kind=item.kind,
                        queryable=queryable,
                        api_only=item.api_only,
                    )
                )
            return TreeOut(spaces=list(spaces.values()))

    async def search(
        self, principal: Principal, q: str, kinds: tuple[str, ...], limit: int = 20
    ) -> SearchOut:
        if (
            len(q) > 200
            or not 1 <= limit <= 50
            or not kinds
            or any(k not in ("dataset", "metric", "api", "action", "dimension") for k in kinds)
        ):
            raise SourceConflict("validation_failed")
        async with self.db.in_tenant(principal.tenant_id) as tx:
            snapshot = await _snapshot(tx, principal, feature=True)
            items = []
            if "dataset" in kinds:
                for _, _, _, v in await self._datasets(tx, snapshot, principal):
                    items.append(
                        SearchItem(
                            kind="dataset",
                            id=v.id,
                            name=v.full_name,
                            label=v.label,
                            description=v.description,
                            score=0.0,
                        )
                    )
            if "action" in kinds:
                now = await tx.fetchval("SELECT clock_timestamp()")
                actions = await tx.fetch(
                    "SELECT id,key,name,description FROM df.actions ORDER BY id LIMIT 5001"
                )
                if len(actions) > 5000:
                    raise SourceConflict("source_state_invalid")
                for a in actions:
                    if not decide_resource(
                        snapshot.principal, "action", str(a["id"]), "discover", snapshot.grants, now
                    ):
                        continue
                    items.append(
                        SearchItem(
                            kind="action",
                            id=a["id"],
                            name=a["key"],
                            label=a["name"],
                            description=a["description"],
                            score=0.0,
                        )
                    )
            scores = keyword_scores(
                q, [(item.name, item.label, item.description) for item in items]
            )
            for item, score in zip(items, scores, strict=True):
                item.score = score
            items = [item for item in items if item.score > 0]
            items.sort(key=lambda item: (-item.score, item.kind, item.name, str(item.id)))
            return SearchOut(items=items[:limit], total=len(items))
