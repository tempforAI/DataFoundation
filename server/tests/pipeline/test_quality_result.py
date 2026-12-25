"""Exact aggregate policy, malformed result rejection and snapshot gating."""

from decimal import Decimal
from uuid import UUID

import pytest

from datafoundation.pipeline.quality_result import (
    QualityGate,
    QualityInvalid,
    QualityResult,
    RuleCheck,
    evaluate,
    parse_threshold,
    summarize,
)

A, B = UUID(int=1), UUID(int=2)


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"max_violations": True},
        {"max_violations": -1},
        {"max_violations": 2**63},
        {"max_ratio": True},
        {"max_ratio": float("nan")},
        {"max_ratio": float("inf")},
        {"max_ratio": -0.1},
        {"max_ratio": 1.01},
        {"max_ratio": "0.1"},
        {"max_ratio": Decimal("1e-100")},
        {"max_ratio": 0, "max_violations": 0},
    ],
)
def test_invalid_threshold(raw: dict[str, object]) -> None:
    with pytest.raises(QualityInvalid):
        parse_threshold(raw)


def test_exact_ratio_comparison_and_no_truncated_denominator() -> None:
    threshold = parse_threshold({"max_ratio": Decimal("0.1")})
    assert evaluate("range", threshold, {"violations": 1, "total": 10}).status == "pass"
    assert evaluate("range", threshold, {"violations": 1, "total": 9}).status == "fail"
    assert evaluate("unique", threshold, {"violations": 0, "total": 0}).ratio == 0
    assert evaluate("custom_sql", threshold, {"violations": 0}).status == "error"
    assert evaluate("range", threshold, {"violations": 2, "total": 1}).status == "error"
    # The binary float display of this ratio rounds to 0.1, but it is above.
    total = 9_000_000_000_000_000_000
    violations = total // 10 + 1
    result = evaluate("enum", threshold, {"violations": violations, "total": total})
    assert result.ratio == 0.1 and result.status == "fail"


def test_aggregate_row_count_and_custom_sql() -> None:
    absolute = parse_threshold({"max_violations": 0})
    row_count = evaluate("row_count", absolute, {"violations": 1, "total": 0})
    assert row_count.status == "fail" and row_count.ratio is None
    custom = evaluate("custom_sql", absolute, {"violations": 1})
    assert custom.status == "fail" and custom.total is None
    assert evaluate("freshness", absolute, {"violations": 2, "total": 20}).status == "error"
    assert evaluate("not_null", absolute, {"violations": False, "total": 10}).status == "error"
    assert (
        evaluate("not_null", absolute, {"violations": 0, "total": 10, "raw": "private"}).status
        == "error"
    )


def test_current_snapshot_pending_block_and_warn_semantics() -> None:
    absolute = parse_threshold({"max_violations": 0})
    ok = evaluate("not_null", absolute, {"violations": 0, "total": 1})
    bad = evaluate("not_null", absolute, {"violations": 1, "total": 1})
    error = evaluate("not_null", absolute, {"violations": 0})
    assert summarize([]) == QualityGate("unknown", True)
    assert summarize([RuleCheck(A, "block", True, ok, True, 4)], written_snapshot=5) == QualityGate(
        "unknown", False
    )
    assert summarize([RuleCheck(A, "block", True, ok, True, 5)], written_snapshot=5) == QualityGate(
        "ok", True
    )
    assert summarize([RuleCheck(A, "block", True, error)]) == QualityGate("failed", False)
    assert summarize([RuleCheck(A, "warn", True, bad)]) == QualityGate("warn", True)
    assert summarize(
        [RuleCheck(A, "warn", True, bad), RuleCheck(B, "block", True, None)]
    ) == QualityGate("warn", False)
    assert summarize([RuleCheck(A, "block", False, bad)]) == QualityGate("unknown", True)
    assert summarize([RuleCheck(A, "warn", True, error)]) == QualityGate("unknown", True)
    with pytest.raises(QualityInvalid):
        summarize([RuleCheck(A, "block", True, ok), RuleCheck(A, "warn", True, ok)])


def test_incomplete_persisted_pass_cannot_release_block() -> None:
    bad = QualityResult("pass", None, None, None)
    assert summarize([RuleCheck(A, "block", True, bad)]) == QualityGate("failed", False)
    inconsistent = QualityResult("pass", 5, 10, 0.0)
    assert summarize([RuleCheck(A, "block", True, inconsistent)]) == QualityGate("failed", False)
