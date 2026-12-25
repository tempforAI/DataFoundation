"""Actual gateway compilation of a deterministic simple metric draft."""

from dataclasses import replace
from datetime import date

import pytest
from sqlglot import exp, parse_one

from datafoundation.semantic.simple_compile import SimpleQuery, compile_simple
from datafoundation.semantic.simple_document import DocInvalid
from tests.semantic.test_simple_document import CATALOG, NOW, PUBLISHER, _doc, _validate


def _query() -> SimpleQuery:
    return SimpleQuery("sales", ("orders.line",), date(2026, 1, 1), date(2026, 2, 1))


def test_real_gateway_compiles_direct_metric() -> None:
    checked = _validate(_doc())
    plan = compile_simple(checked, _query(), catalog=CATALOG, actor=PUBLISHER, grants=(), now=NOW)
    assert plan == compile_simple(
        checked, _query(), catalog=CATALOG, actor=PUBLISHER, grants=(), now=NOW
    )
    assert plan.columns == ("orders__line", "sales")
    assert plan.rewritten.datasets == ("raw.orders",)
    assert not any(plan.rewritten.output_masks)
    assert "SUM" in plan.logical_sql and "GROUP BY" in plan.logical_sql
    # The real gateway may preserve safe typed date literals rather than
    # bind them. The values originate only from the date objects in the
    # private AST builder, not string input.
    actual = parse_one(plan.rewritten.sql, read="duckdb")
    literal_dates = {item.this for item in actual.find_all(exp.Literal) if item.is_string}
    assert {"2026-01-01", "2026-02-01"} <= literal_dates | {
        str(value) for value in plan.rewritten.parameters.values()
    }


def test_current_hidden_or_changed_metric_refuses() -> None:
    checked = _validate(_doc())
    entry = CATALOG["raw.orders"]
    changed = replace(
        entry,
        dataset=replace(
            entry.dataset,
            columns=tuple(
                replace(c, engine_type="BIGINT") if c.name == "amount" else c
                for c in entry.dataset.columns
            ),
        ),
    )
    with pytest.raises(DocInvalid, match="semantic_source_drift"):
        compile_simple(
            checked, _query(), catalog={"raw.orders": changed}, actor=PUBLISHER, grants=(), now=NOW
        )
    with pytest.raises(DocInvalid, match="unknown_dimension"):
        compile_simple(
            checked,
            replace(_query(), dimensions=("other.line",)),
            catalog=CATALOG,
            actor=PUBLISHER,
            grants=(),
            now=NOW,
        )
