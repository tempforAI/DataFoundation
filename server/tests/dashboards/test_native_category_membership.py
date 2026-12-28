"""Ordinary checked categorical membership in the current dashboard and gateway."""

import json
from copy import deepcopy
from decimal import Decimal

from sqlglot import exp, parse_one

from datafoundation.semantic.simple_compile import CompiledSimple
from tests.dashboards.test_native_category_equalities import _context, _eq, _native, _planned
from tests.dashboards.test_simple_plan import _spec


def _in(left: str, *values: str) -> dict[str, str | list[str]]:
    return {"left": left, "op": "in", "value": list(values)}


def _memberships(
    compiled: CompiledSimple, expected: tuple[tuple[str, tuple[str, ...]], ...]
) -> None:
    statement = parse_one(compiled.logical_sql, read="duckdb")
    observed: list[tuple[str, tuple[str, ...]]] = []
    for term in statement.find_all(exp.In):
        assert isinstance(term.this, exp.Column)
        assert term.args.get("query") is None
        values = []
        for literal in term.expressions:
            assert isinstance(literal, exp.Literal) and literal.is_string
            values.append(str(literal.this))
        observed.append((term.this.name, tuple(values)))
    assert sorted(observed) == sorted(expected)


def test_checked_memberships_filter_native_metrics_and_topn() -> None:
    semantic, catalog = _context()
    panel = _spec()
    channels = ("Dealer's branch", "Retail")
    lines = ("North", "South")
    panel["widgets"][0]["query"]["where"] = [
        [_in("orders.channel", *channels), _in("orders.line", *lines)]
    ]
    grouped = panel["widgets"][1]["query"]
    grouped["where"] = [[_in("orders.channel", *channels)]]
    grouped["order"] = [{"by": "total", "dir": "desc"}, {"by": "orders.line", "dir": "asc"}]
    grouped["limit"] = 2
    saved, (kpi, topn) = _planned(panel, semantic, catalog)
    assert json.loads(saved.canonical_json)["widgets"][0]["query"]["where"] == [
        [_in("orders.channel", *channels), _in("orders.line", *lines)]
    ]
    assert kpi.columns == ("sales",) and topn.columns == ("orders__line", "total")
    _memberships(kpi, (("channel", channels), ("line", lines)))
    _memberships(topn, (("channel", channels),))
    limit = parse_one(topn.rewritten.sql, read="duckdb").args.get("limit")
    assert isinstance(limit, exp.Limit) and isinstance(limit.expression, exp.Literal)
    assert int(limit.expression.this) == 3 and topn.rewritten.max_rows == 2

    complete_panel = deepcopy(panel)
    complete_panel["widgets"] = complete_panel["widgets"][1:]
    complete_panel["widgets"][0]["query"]["limit"] = 4
    _, (complete,) = _planned(complete_panel, semantic, catalog)
    scalar_rows, topn_rows, complete_rows = _native(kpi, topn, complete)
    assert scalar_rows == [(Decimal("260.00"),)]
    assert isinstance(scalar_rows[0][0], Decimal)
    assert topn_rows == [
        ("North", Decimal("230.00")),
        ("South", Decimal("30.00")),
        ("East", Decimal("8.00")),
    ]
    assert complete_rows == [*topn_rows, ("West", None)]
    assert all(isinstance(row[1], Decimal) for row in topn_rows)


def test_membership_singleton_and_mixed_equalities_keep_other_cards_independent() -> None:
    semantic, catalog = _context()
    panel = _spec()
    _, baseline = _planned(panel, semantic, catalog)

    equality_panel = deepcopy(panel)
    equality_panel["widgets"][0]["query"]["where"] = [[_eq("orders.channel", "Dealer's branch")]]
    _, equality = _planned(equality_panel, semantic, catalog)
    membership_panel = deepcopy(panel)
    membership_panel["widgets"][0]["query"]["where"] = [[_in("orders.channel", "Dealer's branch")]]
    _, membership = _planned(membership_panel, semantic, catalog)

    mixed_panel = deepcopy(panel)
    mixed_panel["widgets"][0]["query"]["where"] = [
        [_in("orders.channel", "Dealer's branch", "Retail"), _eq("orders.line", "North")]
    ]
    _, mixed = _planned(mixed_panel, semantic, catalog)
    _memberships(membership[0], (("channel", ("Dealer's branch",)),))
    _memberships(mixed[0], (("channel", ("Dealer's branch", "Retail")),))
    for pair in (equality, membership, mixed):
        assert pair[1].logical_sql == baseline[1].logical_sql
        assert pair[1].rewritten.sql == baseline[1].rewritten.sql

    scalar, groups, equal, single, both, independent = _native(
        *baseline, equality[0], membership[0], *mixed
    )
    assert scalar == [(Decimal("338.00"),)]
    assert groups == [
        ("North", Decimal("230.00")),
        ("South", Decimal("100.00")),
        ("East", Decimal("8.00")),
        ("West", None),
    ]
    assert equal == single == [(Decimal("68.00"),)]
    assert both == [(Decimal("230.00"),)]
    assert independent == groups
    assert all(isinstance(row[0][0], Decimal) for row in (scalar, equal, single, both))
