"""Pure phase-two model reference and dependency-graph rules (08 §§5, 7, 9).

Inputs are future trusted tenant catalog/dependency rows, not caller-supplied
authority. There is no model registry, SQL execution, scheduler or metadata
write here. Every publication/run still needs the existing gateway and fresh
source policy, actual output description, and a transaction/CAS of the graph.
"""

from __future__ import annotations

import heapq
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal
from uuid import UUID

from datafoundation.policy.decision import DatasetSpec

Layer = Literal["dwd", "dws", "ads"]
Materialization = Literal["view", "table", "incremental"]
_RANK = {"dwd": 0, "dws": 1, "ads": 2}
_ALLOWED = {
    "dwd": frozenset({"raw", "zens", "dwd"}),
    "dws": frozenset({"dwd", "dws", "zens"}),
    "ads": frozenset({"raw", "zens", "dwd", "dws", "ads"}),
}
_NAME = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_MAX_MODELS = 2000
_MAX_EDGES = 20000


class ModelGraphInvalid(ValueError):
    """Code and internal IDs only; a later public route must scope cycle details."""

    def __init__(self, code: str, *, cycle: tuple[UUID, ...] = ()) -> None:
        super().__init__(code)
        self.code = code
        self.cycle = cycle


def check_reference(layer: Layer, materialization: Materialization, dataset: DatasetSpec) -> None:
    """Enforce exact layer matrix before any source plan is admitted."""
    if layer not in _RANK or materialization not in ("view", "table", "incremental"):
        raise ModelGraphInvalid("model_layer_violation")
    if dataset.kind == "federated" and layer == "dwd" and materialization != "view":
        return
    if dataset.kind == "lake" and dataset.space in _ALLOWED[layer]:
        return
    # No API relation or unregistered/custom lake space. DWS cannot skip the
    # DWD layer and read raw/federated directly; ADS only references lake layers.
    raise ModelGraphInvalid("model_layer_violation")


@dataclass(frozen=True)
class ModelNode:
    id: UUID
    tenant_id: UUID
    layer: Layer
    name: str = field(repr=False)
    # Only dependencies that have already resolved to model IDs. Input datasets
    # not produced by a model do not become invented graph nodes.
    upstream_models: tuple[UUID, ...] = field(repr=False)

    def __post_init__(self) -> None:
        if (
            type(self.id) is not UUID
            or self.id.int == 0
            or type(self.tenant_id) is not UUID
            or self.tenant_id.int == 0
            or self.layer not in _RANK
            or not isinstance(self.name, str)
            or not _NAME.fullmatch(self.name)
            or self.name.startswith("df_")
            or type(self.upstream_models) is not tuple
            or len(self.upstream_models) > _MAX_MODELS
            or any(type(item) is not UUID or item.int == 0 for item in self.upstream_models)
            or len(set(self.upstream_models)) != len(self.upstream_models)
        ):
            raise ModelGraphInvalid("model_ref_not_found")

    def sort_key(self) -> tuple[int, str, str]:
        return _RANK[self.layer], self.name, self.id.hex


@dataclass(frozen=True)
class ModelGraph:
    tenant_id: UUID
    nodes: Mapping[UUID, ModelNode] = field(repr=False)
    downstream: Mapping[UUID, tuple[UUID, ...]] = field(repr=False)
    order: tuple[UUID, ...]

    def from_model(self, model_id: UUID) -> tuple[UUID, ...]:
        """Root plus actual descendants, filtered from the validated DAG order."""
        if model_id not in self.nodes:
            raise ModelGraphInvalid("model_ref_not_found")
        reached = {model_id}
        pending = [model_id]
        for current in pending:
            for child in self.downstream[current]:
                if child not in reached:
                    reached.add(child)
                    pending.append(child)
        return tuple(node for node in self.order if node in reached)


def _cycle(nodes: Mapping[UUID, ModelNode], remaining: frozenset[UUID]) -> tuple[UUID, ...]:
    """Return a genuine cycle, not merely a downstream node blocked by one.

    Iterative DFS avoids recursion on a long but bounded tenant graph. Walk
    upstream edges; reverse the closed path for the dependency-to-child order.
    """
    active: dict[UUID, int] = {}
    complete: set[UUID] = set()
    path: list[UUID] = []
    for start in sorted(remaining, key=lambda node: nodes[node].sort_key()):
        if start in complete:
            continue
        path.append(start)
        active[start] = 0
        stack = [
            (start, iter(sorted(nodes[start].upstream_models, key=lambda n: nodes[n].sort_key())))
        ]
        while stack:
            current, edges = stack[-1]
            parent = next(edges, None)
            if parent is None:
                stack.pop()
                path.pop()
                active.pop(current)
                complete.add(current)
                continue
            if parent not in remaining or parent in complete:
                continue
            if parent in active:
                closed = [*path[active[parent] :], parent]
                return tuple(reversed(closed))
            active[parent] = len(path)
            path.append(parent)
            stack.append(
                (
                    parent,
                    iter(sorted(nodes[parent].upstream_models, key=lambda n: nodes[n].sort_key())),
                )
            )
    raise ModelGraphInvalid("model_cycle")


def build_graph(tenant_id: UUID, rows: Sequence[ModelNode]) -> ModelGraph:
    """Bounded Kahn ordering; reject stale references and cross-tenant rows."""
    if type(tenant_id) is not UUID or tenant_id.int == 0 or len(rows) > _MAX_MODELS:
        raise ModelGraphInvalid("model_ref_not_found")
    nodes: dict[UUID, ModelNode] = {}
    names: set[tuple[str, str]] = set()
    edge_count = 0
    for row in rows:
        if (
            type(row) is not ModelNode
            or row.tenant_id != tenant_id
            or row.id in nodes
            or (row.layer, row.name) in names
        ):
            raise ModelGraphInvalid("model_ref_not_found")
        nodes[row.id] = row
        names.add((row.layer, row.name))
        edge_count += len(row.upstream_models)
        if edge_count > _MAX_EDGES:
            raise ModelGraphInvalid("model_ref_not_found")
    followers: dict[UUID, list[UUID]] = {node: [] for node in nodes}
    incoming: dict[UUID, int] = {}
    for row in rows:
        incoming[row.id] = len(row.upstream_models)
        for parent_id in row.upstream_models:
            parent = nodes.get(parent_id)
            if parent is None:
                raise ModelGraphInvalid("model_ref_not_found")
            if parent.layer not in _ALLOWED[row.layer]:
                raise ModelGraphInvalid("model_layer_violation")
            followers[parent_id].append(row.id)
    ready = [(row.sort_key(), row.id) for row in rows if incoming[row.id] == 0]
    heapq.heapify(ready)
    ordered: list[UUID] = []
    while ready:
        _, node = heapq.heappop(ready)
        ordered.append(node)
        for successor in followers[node]:
            incoming[successor] -= 1
            if incoming[successor] == 0:
                heapq.heappush(ready, (nodes[successor].sort_key(), successor))
    if len(ordered) != len(nodes):
        remaining = frozenset(node for node, count in incoming.items() if count > 0)
        raise ModelGraphInvalid("model_cycle", cycle=_cycle(nodes, remaining))
    return ModelGraph(
        tenant_id,
        MappingProxyType(nodes),
        MappingProxyType(
            {
                node: tuple(sorted(children, key=lambda key: nodes[key].sort_key()))
                for node, children in followers.items()
            }
        ),
        tuple(ordered),
    )
