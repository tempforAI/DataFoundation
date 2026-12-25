"""Bounded table-level provenance from actual persisted source/dataset edges.

No traversal through undiscoverable endpoints, no inferred model/column graph.
Phase-one source/dataset edges are source->dataset; both means union of the
directed upstream and downstream graph, never expansion into sibling datasets.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from datafoundation.connect.catalog_read import _current_features
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.service import _active
from datafoundation.engine.factory import EngineUnavailable
from datafoundation.engine.file_views import relative_file
from datafoundation.policy.decision import PolicyError, decide, decide_resource
from datafoundation.policy.repository import Snapshot, load_snapshot_tx
from datafoundation.store import Database, Row, Tx
from datafoundation.tenancy.principal import Principal

NodeType = Literal["source", "dataset"]
Direction = Literal["up", "down", "both"]
ViaType = Literal["registration", "upload"]
MAX_NODES = 128
MAX_EDGES = 256
MAX_SCAN = 512


class GraphNode(BaseModel):
    type: NodeType
    id: UUID
    name: str
    label: str


class GraphVia(BaseModel):
    type: ViaType
    id: UUID


class GraphEdge(BaseModel):
    from_: str = Field(alias="from")
    to: str
    via: GraphVia

    # Field alias is applied by the response model, not a user-supplied node key.
    model_config = ConfigDict(populate_by_name=True)


class GraphOut(BaseModel):
    nodes: list[GraphNode]
    edges: list[GraphEdge]
    truncated: bool
    hidden_count: int


@dataclass(frozen=True, order=True)
class NodeKey:
    type: NodeType
    id: UUID

    def wire(self) -> str:
        return f"{self.type}:{self.id}"


def _canonical(raw: object) -> UUID | None:
    if not isinstance(raw, str) or len(raw) != 36:
        return None
    try:
        value = UUID(raw)
    except ValueError:
        return None
    return value if str(value) == raw else None


def parse_node(raw: str) -> NodeKey:
    kind, sep, value = raw.partition(":")
    id_ = _canonical(value)
    if not sep or id_ is None:
        raise SourceConflict("resource_not_found")
    if kind == "source":
        return NodeKey("source", id_)
    if kind == "dataset":
        return NodeKey("dataset", id_)
    raise SourceConflict("resource_not_found")


@dataclass(frozen=True)
class EdgeProof:
    source: UUID
    dataset: UUID
    via_type: ViaType
    via: UUID

    @property
    def left(self) -> NodeKey:
        return NodeKey("source", self.source)

    @property
    def right(self) -> NodeKey:
        return NodeKey("dataset", self.dataset)


def _edge(row: Row) -> EdgeProof | None:
    source, dataset, via = map(_canonical, (row["from_id"], row["to_id"], row["via_id"]))
    if source is None or dataset is None or via is None:
        return None
    kind = row["via_type"]
    if kind == "registration" and via == dataset:
        return EdgeProof(source, dataset, "registration", via)
    if kind == "upload":
        return EdgeProof(source, dataset, "upload", via)
    return None


async def _adjacent(tx: Tx, tenant: UUID, root: NodeKey, direction: Direction) -> list[Row]:
    # The existing PK starts (tenant_id, from_type, from_id), and
    # lineage_edges_to_idx starts (tenant_id, to_type, to_id).
    # Phase-one only source->dataset, therefore max directed depth is one.
    if root.type == "source" and direction in {"both", "down"}:
        return await tx.fetch(
            """SELECT from_id,to_id,via_type,via_id FROM df.lineage_edges
              WHERE tenant_id=$1 AND from_type='source' AND from_id=$2
                AND to_type='dataset' AND via_type IN ('registration','upload')
              ORDER BY to_id,via_type,via_id LIMIT $3""",
            tenant,
            str(root.id),
            MAX_SCAN + 1,
        )
    if root.type == "dataset" and direction in {"both", "up"}:
        return await tx.fetch(
            """SELECT from_id,to_id,via_type,via_id FROM df.lineage_edges
              WHERE tenant_id=$1 AND to_type='dataset' AND to_id=$2
                AND from_type='source' AND via_type IN ('registration','upload')
              ORDER BY from_id,via_type,via_id LIMIT $3""",
            tenant,
            str(root.id),
            MAX_SCAN + 1,
        )
    return []


async def _sources(tx: Tx, tenant: UUID, ids: set[UUID]) -> dict[UUID, Row]:
    if not ids:
        return {}
    rows = await tx.fetch(
        """SELECT id,key,name,type FROM df.sources
          WHERE tenant_id=$1 AND id=ANY($2::uuid[]) AND lifecycle<>'deleted'""",
        tenant,
        sorted(ids),
    )
    return {row["id"]: row for row in rows}


async def _datasets(tx: Tx, tenant: UUID, ids: set[UUID]) -> dict[UUID, Row]:
    if not ids:
        return {}
    rows = await tx.fetch(
        """SELECT id,space,name,label,kind,storage,origin,source_id,physical::text
          FROM df.datasets WHERE tenant_id=$1 AND id=ANY($2::uuid[])""",
        tenant,
        sorted(ids),
    )
    return {row["id"]: row for row in rows}


async def _versions(tx: Tx, tenant: UUID, ids: set[UUID]) -> dict[UUID, Row]:
    if not ids:
        return {}
    rows = await tx.fetch(
        """SELECT id,source_id FROM df.file_versions
          WHERE tenant_id=$1 AND id=ANY($2::uuid[]) AND status='ready'""",
        tenant,
        sorted(ids),
    )
    return {row["id"]: row for row in rows}


def _proven(
    tenant: UUID,
    edge: EdgeProof,
    sources: dict[UUID, Row],
    datasets: dict[UUID, Row],
    versions: dict[UUID, Row],
) -> bool:
    source, dataset = sources.get(edge.source), datasets.get(edge.dataset)
    if source is None or dataset is None:
        return False
    if edge.via_type == "registration":
        # A stored registration edge is evidence only when the real direct
        # binding still names that source and dataset. Never use caller IDs.
        return (
            edge.via == edge.dataset
            and dataset["source_id"] == edge.source
            and (
                (dataset["kind"] == "federated" and dataset["origin"] in {"table", "view_sql"})
                or (dataset["kind"] == "api" and dataset["origin"] == "endpoint")
            )
        )
    version = versions.get(edge.via)
    if (
        version is None
        or version["source_id"] != edge.source
        or source["type"] != "file"
        or dataset["kind"] != "lake"
        or dataset["storage"] != "file_snapshot"
        or dataset["origin"] != "upload"
        or dataset["space"] != "raw"
        or dataset["source_id"] is not None
    ):
        return False
    try:
        physical: object = json.loads(dataset["physical"])
        path = relative_file(tenant, edge.source, edge.via, dataset["name"])
    except (ValueError, TypeError, EngineUnavailable):
        return False
    return isinstance(physical, dict) and physical == {
        "file_version_id": str(edge.via),
        "path": str(path),
    }


def _visible(
    key: NodeKey,
    snapshot: Snapshot,
    now: datetime,
    sources: dict[UUID, Row],
    datasets: dict[UUID, Row],
) -> GraphNode | None:
    if key.type == "source":
        row = sources.get(key.id)
        if row is not None and decide_resource(
            snapshot.principal, "source", str(key.id), "discover", snapshot.grants, now
        ):
            return GraphNode(type="source", id=key.id, name=row["key"], label=row["name"])
        return None
    row = datasets.get(key.id)
    ds = next((item for item in snapshot.datasets if item.id == key.id), None)
    if row is None or ds is None:
        return None
    try:
        if not decide(snapshot.principal, ds, "discover", snapshot.grants, now).discoverable:
            return None
    except PolicyError:
        return None
    return GraphNode(
        type="dataset", id=key.id, name=f"{row['space']}.{row['name']}", label=row["label"]
    )


class LineageRead:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def graph(
        self, principal: Principal, root: NodeKey, direction: Direction, depth: int
    ) -> GraphOut:
        if direction not in {"up", "down", "both"} or not 1 <= depth <= 10:
            raise SourceConflict("resource_not_found")
        tenant = principal.tenant_id
        # A true repeatable read snapshot is required for current authorization,
        # edge proof and metadata. No lock or network operation outside DB.
        async with self.db.in_tenant(tenant, isolation="repeatable_read") as tx:
            await _active(tx, principal)
            # Establish global session/feature state independently of the
            # requested ID. A hidden oversized dataset must not differ from a
            # nonexistent root via a target-specific scoped-policy error.
            first = await load_snapshot_tx(
                tx,
                tenant,
                principal.user_id,
                "web",
                dataset_ids=frozenset(),
            )
            if "df.catalog.view" not in await _current_features(tx, first, principal):
                raise SourceConflict("permission_denied")
            if root.type == "dataset":
                try:
                    first = await load_snapshot_tx(
                        tx,
                        tenant,
                        principal.user_id,
                        "web",
                        dataset_ids=frozenset({root.id}),
                    )
                except PolicyError:
                    raise SourceConflict("resource_not_found") from None
            now = await tx.fetchval("SELECT clock_timestamp()")
            root_sources = await _sources(tx, tenant, {root.id} if root.type == "source" else set())
            root_datasets = await _datasets(
                tx, tenant, {root.id} if root.type == "dataset" else set()
            )
            origin = _visible(root, first, now, root_sources, root_datasets)
            if origin is None:
                # The same category for absent, hidden, foreign, retired or
                # unsupported root; do not query adjacency for a denied root.
                raise SourceConflict("resource_not_found")
            raw = await _adjacent(tx, tenant, root, direction)
            truncated = len(raw) > MAX_SCAN
            edges: list[EdgeProof] = []
            targets = {root}
            for row in raw[:MAX_SCAN]:
                edge = _edge(row)
                if edge is None:
                    continue
                other = edge.right if root == edge.left else edge.left
                if other not in targets and len(targets) >= 200:
                    truncated = True
                    continue
                targets.add(other)
                edges.append(edge)
            sources = await _sources(tx, tenant, {edge.source for edge in edges})
            datasets = await _datasets(tx, tenant, {edge.dataset for edge in edges})
            versions = await _versions(
                tx, tenant, {edge.via for edge in edges if edge.via_type == "upload"}
            )
            # Authorize only actual bounded candidate datasets, then a single
            # bounded graph walk. No per-edge queries or full lineage table read.
            if not edges:
                return GraphOut(nodes=[origin], edges=[], truncated=truncated, hidden_count=0)
            try:
                snapshot = await load_snapshot_tx(
                    tx,
                    tenant,
                    principal.user_id,
                    "web",
                    dataset_ids=frozenset(datasets),
                )
            except PolicyError:
                # A bounded policy segment must not use incomplete inputs, nor
                # count unknown hidden candidates as if proven. Root is already
                # authorized; report only that this expansion is incomplete.
                return GraphOut(nodes=[origin], edges=[], truncated=True, hidden_count=0)
            nodes = {root: origin}
            hidden: set[NodeKey] = set()
            visible_edges: list[GraphEdge] = []
            seen: set[EdgeProof] = set()
            visibility: dict[NodeKey, GraphNode | None] = {root: origin}
            for edge in edges:
                if edge in seen or not _proven(tenant, edge, sources, datasets, versions):
                    continue
                seen.add(edge)
                other = edge.right if root == edge.left else edge.left
                if other not in visibility:
                    visibility[other] = _visible(other, snapshot, now, sources, datasets)
                node = visibility[other]
                if node is None:
                    # Hidden endpoint has no public ID, name, via, type, or
                    # traversal. Count only bounded distinct proven endpoints.
                    hidden.add(other)
                    if len(hidden) > MAX_NODES:
                        truncated = True
                    continue
                if other not in nodes and len(nodes) >= MAX_NODES:
                    truncated = True
                    continue
                if len(visible_edges) >= MAX_EDGES:
                    truncated = True
                    continue
                nodes[other] = node
                visible_edges.append(
                    GraphEdge(
                        from_=edge.left.wire(),
                        to=edge.right.wire(),
                        via=GraphVia(type=edge.via_type, id=edge.via),
                    )
                )
            return GraphOut(
                nodes=list(nodes.values()),
                edges=visible_edges,
                truncated=truncated,
                hidden_count=min(len(hidden), MAX_NODES),
            )
