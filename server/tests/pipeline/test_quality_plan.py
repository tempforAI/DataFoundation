"""Production gateway template analysis; no native reads in this fixture."""

from dataclasses import replace
from uuid import UUID

import pytest

from datafoundation.pipeline.quality_plan import QualityPlan, compile_quality
from datafoundation.pipeline.quality_result import QualityInvalid, RuleKind
from datafoundation.policy.decision import Grant
from tests.pipeline.test_model_analysis import QUERY_ENTRY
from tests.pipeline.test_sync_definition import (
    FEATURES,
    NOW,
    PRINCIPAL,
    SOURCE,
    TENANT,
    A,
    B,
)


def compile_template(
    kind: RuleKind,
    params: dict[str, object],
    *,
    grants: tuple[Grant, ...] = (),
    member: bool = False,
) -> QualityPlan:
    owner = replace(PRINCIPAL, account_role="member") if member else PRINCIPAL
    return compile_quality(
        kind,
        params,
        entry=QUERY_ENTRY,
        owner=owner,
        features=FEATURES,
        grants=grants,
        now=NOW,
        run_on="manual",
    )


@pytest.mark.parametrize(
    ("kind", "params"),
    [
        ("not_null", {"column": "id"}),
        ("unique", {"columns": ["id"]}),
        ("range", {"column": "amount", "min": 0, "max": 10, "inclusive": True}),
        ("row_count", {"min": 1, "max": 10}),
    ],
)
def test_real_gateway_one_aggregate_plan(kind: RuleKind, params: dict[str, object]) -> None:
    result = compile_template(kind, params)
    assert result.query.datasets == ("raw.orders",)
    assert result.query.max_rows == 1 and not any(result.query.output_masks)
    assert '"violations"' in result.query.sql and '"total"' in result.query.sql


def test_counts_require_unfiltered_owner_and_visible_inputs() -> None:
    broad = Grant(
        TENANT,
        UUID(int=20),
        "everyone",
        None,
        "dataset",
        str(SOURCE),
        frozenset({"query"}),
        column_default="visible",
    )
    assert compile_template(
        "row_count", {"min": 1}, grants=(broad,), member=True
    ).query.datasets == ("raw.orders",)
    with pytest.raises(QualityInvalid):
        compile_template(
            "row_count",
            {"min": 1},
            member=True,
            grants=(replace(broad, row_filter={"col": str(A), "op": "eq", "value": 1}),),
        )
    with pytest.raises(QualityInvalid):
        compile_template(
            "range",
            {"column": "amount", "min": 0},
            member=True,
            grants=(replace(broad, column_rules={str(B): "mask"}),),
        )


@pytest.mark.parametrize(
    ("kind", "params"),
    [
        ("range", {"column": "amount", "min": 20, "max": 10}),
        ("range", {"column": "amount", "min": True}),
        ("range", {"column": "id;SELECT 1", "min": 0}),
        ("unique", {"columns": ["id", "id"]}),
        ("unique", {"columns": []}),
        ("row_count", {"min": True}),
        ("row_count", {"min": 5, "max": 2}),
        ("freshness", {"max_age": "6 hours"}),
        ("custom_sql", {"sql": "SELECT 0 AS violations"}),
    ],
)
def test_unsupported_or_invalid_never_becomes_a_check(
    kind: RuleKind, params: dict[str, object]
) -> None:
    with pytest.raises(QualityInvalid):
        compile_template(kind, params)
