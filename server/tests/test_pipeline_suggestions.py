"""Synthetic authorized profile evidence only; no provider or data fetch."""

from decimal import Decimal
from uuid import UUID

import pytest

from datafoundation.ai.pipeline_suggestions import (
    ColumnProfile,
    SuggestionInvalid,
    UniqueEvidence,
    recommend_quality,
)
from datafoundation.policy.decision import ColumnSpec

A, B, C, D, E = [UUID(int=i) for i in range(1, 6)]
COLS = (
    ColumnSpec(A, "order_id", "id", "BIGINT", "public", semantic_type="code"),
    ColumnSpec(B, "amount", "amount", "DECIMAL(12,2)", "internal", semantic_type="money"),
    ColumnSpec(C, "private_id", "private", "BIGINT", "secret", semantic_type="code"),
    ColumnSpec(D, "reported_at", "start", "TIMESTAMPTZ", "internal"),
    ColumnSpec(E, "finished_at", "end", "TIMESTAMPTZ", "internal"),
)


def test_evidence_candidates_not_automatic_rules() -> None:
    profiles = {
        A: ColumnProfile(A, 1000, 1000),
        B: ColumnProfile(B, 1000, 1000, Decimal("0"), Decimal("45"), Decimal("40.25")),
        C: ColumnProfile(C, 1000, 1000),
    }
    result = recommend_quality(
        COLS,
        frozenset({A, B, C, D, E}),
        profiles,
        declared_key_groups=frozenset({(A,), (C,)}),
        unique_evidence=(
            UniqueEvidence((A,), 1000, 1000, 1000),
            UniqueEvidence((C,), 1000, 1000, 1000),
        ),
    )
    assert {r.kind for r in result} == {"not_null", "range", "unique", "time_order"}
    assert all(C not in r.column_ids and r.requires_trial and r.severity == "warn" for r in result)
    amount = next(r for r in result if r.kind == "range")
    assert amount.params["max"] == Decimal("120.75")
    assert result == recommend_quality(
        COLS,
        frozenset({A, B, C, D, E}),
        profiles,
        declared_key_groups=frozenset({(A,), (C,)}),
        unique_evidence=(
            UniqueEvidence((A,), 1000, 1000, 1000),
            UniqueEvidence((C,), 1000, 1000, 1000),
        ),
    )


def test_no_guessing_from_insufficient_or_unlawful_profile() -> None:
    profiles = {
        A: ColumnProfile(A, 999, 999),
        B: ColumnProfile(B, 1000, 999, Decimal("-1"), Decimal("80"), Decimal("70")),
    }
    assert not recommend_quality(
        COLS,
        frozenset({A, B}),
        profiles,
        declared_key_groups=frozenset({(A,)}),
        unique_evidence=(UniqueEvidence((A,), 999, 999, 998),),
    )
    # A hidden temporal partner never appears in a proposed rule.
    assert not recommend_quality(COLS, frozenset({D}), {})
    with pytest.raises(SuggestionInvalid):
        recommend_quality(COLS, frozenset({A, B}), {A: ColumnProfile(B, 1000, 1000)})
    with pytest.raises(SuggestionInvalid):
        ColumnProfile(A, 10, 11)
    with pytest.raises(SuggestionInvalid):
        ColumnProfile(A, 10, 9, Decimal("NaN"))
