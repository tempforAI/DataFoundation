"""Pure layer matrix and deterministic, bounded tenant DAG behavior."""

from dataclasses import replace
from uuid import UUID

import pytest

from datafoundation.pipeline.model_graph import (
    Layer,
    Materialization,
    ModelGraphInvalid,
    ModelNode,
    build_graph,
    check_reference,
)
from datafoundation.policy.decision import DatasetSpec

T = UUID(int=1)
A, B, C, D = (UUID(int=i) for i in range(2, 6))


def node(id: UUID, name: str, layer: Layer, *parents: UUID) -> ModelNode:
    return ModelNode(id, T, layer, name, parents)


@pytest.mark.parametrize(
    ("layer", "material", "space", "kind", "allowed"),
    [
        ("dwd", "view", "raw", "lake", True),
        ("dwd", "view", "zens", "lake", True),
        ("dwd", "table", "sales", "federated", True),
        ("dwd", "incremental", "sales", "federated", True),
        ("dwd", "view", "sales", "federated", False),
        ("dwd", "table", "dws", "lake", False),
        ("dws", "view", "raw", "lake", False),
        ("dws", "table", "dwd", "lake", True),
        ("dws", "view", "zens", "lake", True),
        ("ads", "view", "raw", "lake", True),
        ("ads", "table", "sales", "federated", False),
        ("dwd", "table", "api", "api", False),
    ],
)
def test_real_layer_matrix(
    layer: Layer, material: Materialization, space: str, kind: str, allowed: bool
) -> None:
    source = DatasetSpec(T, A, space, "orders", kind, ())
    if allowed:
        check_reference(layer, material, source)
    else:
        with pytest.raises(ModelGraphInvalid, match="model_layer_violation"):
            check_reference(layer, material, source)


def test_dag_order_same_layer_names_and_descendants() -> None:
    a, b = node(A, "zeta", "dwd"), node(B, "alpha", "dwd")
    c, d = node(C, "wide", "dws", A, B), node(D, "dash", "ads", C)
    graph = build_graph(T, [d, a, c, b])
    assert graph.order == (B, A, C, D)
    assert graph.from_model(A) == (A, C, D)
    assert build_graph(T, [a, b, c, d]).order == graph.order
    assert build_graph(T, []).order == ()
    with pytest.raises(ModelGraphInvalid, match="model_ref_not_found"):
        graph.from_model(UUID(int=99))


def test_genuine_cycle_not_its_blocked_descendant() -> None:
    a = node(A, "zeta", "dwd", B)
    b = node(B, "alpha", "dwd", A)
    c = node(C, "wide", "dws", A)
    with pytest.raises(ModelGraphInvalid, match="model_cycle") as exc:
        build_graph(T, [c, a, b])
    assert exc.value.cycle in ((A, B, A), (B, A, B))
    with pytest.raises(ModelGraphInvalid, match="model_cycle") as exc:
        build_graph(T, [node(A, "self", "ads", A)])
    assert exc.value.cycle == (A, A)


def test_stale_cross_tenant_duplicate_and_wrong_layer_refused() -> None:
    a = node(A, "base", "dwd")
    for rows in (
        [node(B, "stale", "dwd", C), a],
        [a, replace(a, tenant_id=UUID(int=30))],
        [a, node(B, "base", "dwd")],
        [a, a],
    ):
        with pytest.raises(ModelGraphInvalid, match="model_ref_not_found"):
            build_graph(T, rows)
    with pytest.raises(ModelGraphInvalid, match="model_layer_violation"):
        build_graph(T, [node(A, "top", "ads"), node(B, "bottom", "dwd", A)])
