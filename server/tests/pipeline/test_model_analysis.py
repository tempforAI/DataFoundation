"""Real production parser and policy in a pure model-analysis fixture."""

from collections.abc import Mapping
from dataclasses import replace

import pytest

from datafoundation.gateway.rewrite import CatalogEntry
from datafoundation.pipeline.model_analysis import ModelAnalysis, analyze_model
from datafoundation.pipeline.model_graph import Layer, Materialization, ModelGraphInvalid
from datafoundation.policy.decision import Grant, PolicyPrincipal
from tests.pipeline.test_sync_definition import (
    ENTRY,
    FEATURES,
    NOW,
    PRINCIPAL,
    SOURCE,
    TENANT,
    A,
    B,
)

# The existing gateway's registered catalog projection excludes system-column
# identifiers. This is the real business-only projection, not permission to
# weaken that guard for a future lake registry.
QUERY_ENTRY = replace(ENTRY, dataset=replace(ENTRY.dataset, columns=ENTRY.dataset.columns[:2]))
LAKE = CatalogEntry(replace(QUERY_ENTRY.dataset, kind="lake"), ("lake", "raw", "orders"))
CATALOG = {"raw.orders": LAKE}


def analyze(
    sql: str,
    *,
    layer: Layer = "dwd",
    materialization: Materialization = "view",
    catalog: Mapping[str, CatalogEntry] = CATALOG,
    owner: PolicyPrincipal = PRINCIPAL,
    grants: tuple[Grant, ...] = (),
) -> ModelAnalysis:
    return analyze_model(
        sql,
        layer=layer,
        materialization=materialization,
        catalog=catalog,
        owner=owner,
        features=FEATURES,
        grants=grants,
        now=NOW,
    )


def test_actual_gateway_dependencies_and_conservative_lineage() -> None:
    result = analyze(
        "WITH t AS (SELECT id,amount FROM raw.orders) SELECT id FROM t WHERE amount > 0"
    )
    assert result.dependencies == (SOURCE,)
    assert result.referenced_columns[SOURCE] == frozenset({A, B})
    assert result.conservative_sensitivity == "internal"
    count = analyze("SELECT count(*) AS n FROM raw.orders")
    assert count.dependencies == (SOURCE,) and count.referenced_columns[SOURCE] == frozenset()
    assert count.conservative_sensitivity == "internal"


def test_count_still_requires_full_rows_no_mask_materialization() -> None:
    member = replace(PRINCIPAL, account_role="member")
    broad = Grant(
        TENANT,
        B,
        "everyone",
        None,
        "dataset",
        str(SOURCE),
        frozenset({"query"}),
        column_default="visible",
    )
    assert analyze(
        "SELECT count(*) FROM raw.orders", owner=member, grants=(broad,)
    ).dependencies == (SOURCE,)
    with pytest.raises(ModelGraphInvalid, match="model_source_forbidden"):
        analyze(
            "SELECT count(*) FROM raw.orders",
            owner=member,
            grants=(replace(broad, row_filter={"col": str(A), "op": "eq", "value": 1}),),
        )
    with pytest.raises(ModelGraphInvalid, match="model_source_forbidden"):
        analyze(
            "SELECT amount FROM raw.orders",
            owner=member,
            grants=(replace(broad, column_rules={str(B): "mask"}),),
        )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "SELECT * FROM generate_series(1,3)",
        "SELECT id FROM raw.orders WHERE id > {{ last_value }}",
        "SELECT id FROM raw.orders; SELECT id FROM raw.orders",
    ],
)
def test_unproved_model_shape_is_not_admitted(sql: str) -> None:
    with pytest.raises(ModelGraphInvalid):
        analyze(sql)


def test_layer_and_actual_lake_view_binding() -> None:
    with pytest.raises(ModelGraphInvalid, match="model_layer_violation"):
        analyze("SELECT id FROM raw.orders", layer="dws")
    with pytest.raises(ModelGraphInvalid, match="model_layer_violation"):
        analyze("SELECT id FROM raw.orders", catalog={"raw.orders": QUERY_ENTRY})
    with pytest.raises(ModelGraphInvalid, match="model_layer_violation"):
        analyze(
            "SELECT id FROM raw.orders",
            catalog={"raw.orders": replace(LAKE, physical=("memory", "main", "orders"))},
        )
    assert analyze(
        "SELECT id FROM raw.orders", catalog={"raw.orders": QUERY_ENTRY}, materialization="table"
    ).dependencies == (SOURCE,)


def test_existing_gateway_rejects_unverified_system_column_registration() -> None:
    # Future lake system-column support needs its own reviewed gateway proof.
    # The first true red was kept: do not loosen the current registration guard.
    with pytest.raises(ModelGraphInvalid, match="model_source_forbidden"):
        analyze("SELECT id FROM raw.orders", catalog={"raw.orders": ENTRY}, materialization="table")
