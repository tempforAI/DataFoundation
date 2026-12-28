"""Ordinary checked categorical equalities reuse the current dashboard and gateway."""

import json
from copy import deepcopy
from dataclasses import replace
from datetime import date
from decimal import Decimal
from importlib.metadata import version
from typing import Any
from uuid import UUID

import duckdb
from sqlglot import exp, parse_one

from datafoundation.dashboards.simple_plan import CheckedDashboard, check_dashboard, plan_dashboard
from datafoundation.gateway.rewrite import CatalogEntry
from datafoundation.policy.decision import ColumnSpec
from datafoundation.semantic.simple_compile import CompiledSimple
from datafoundation.semantic.simple_document import CheckedSimpleDocument, validate_simple_document
from tests.dashboards.test_simple_plan import ACTOR, _spec
from tests.semantic.test_simple_document import CATALOG, NOW, _doc


def _context() -> tuple[CheckedSimpleDocument, dict[str, CatalogEntry]]:
    entry = CATALOG["raw.orders"]
    dataset = replace(
        entry.dataset,
        columns=(
            *entry.dataset.columns,
            ColumnSpec(
                UUID(int=7), "channel", "channel", "VARCHAR", "public", semantic_type="category"
            ),
        ),
    )
    catalog = {"raw.orders": replace(entry, dataset=dataset, physical=("memory", "main", "orders"))}
    raw = _doc()
    raw["semantic_models"][0]["dimensions"].append(
        {"key": "channel", "name": "Channel", "type": "categorical", "column": "channel"}
    )
    metric = deepcopy(raw["metrics"][0])
    metric["key"] = "total"
    metric["name"] = "Total"
    raw["metrics"].append(metric)
    checked = validate_simple_document(
        raw,
        catalog=catalog,
        publisher=ACTOR,
        features=frozenset({"df.metric.manage"}),
        grants=(),
        now=NOW,
    )
    return checked, catalog


def _planned(
    panel: dict[str, Any], semantic: CheckedSimpleDocument, catalog: dict[str, CatalogEntry]
) -> tuple[CheckedDashboard, tuple[CompiledSimple, ...]]:
    saved = check_dashboard(panel, semantic, catalog=catalog, actor=ACTOR, grants=(), now=NOW)
    plans = plan_dashboard(
        saved, semantic, catalog=catalog, actor=ACTOR, grants=(), now=NOW, filters={}
    )
    compiled: list[CompiledSimple] = []
    for plan in plans:
        assert plan.error is None and plan.compiled is not None
        query = plan.compiled
        assert query.rewritten.datasets == ("raw.orders",)
        assert not any(query.rewritten.output_masks) and not query.rewritten.visible_relations
        compiled.append(query)
    return saved, tuple(compiled)


def _eq(left: str, value: str) -> dict[str, str]:
    return {"left": left, "op": "eq", "value": value}


def _equalities(compiled: CompiledSimple, expected: tuple[tuple[str, str], ...]) -> None:
    statement = parse_one(compiled.logical_sql, read="duckdb")
    observed: list[tuple[str, str]] = []
    for term in statement.find_all(exp.EQ):
        assert isinstance(term.this, exp.Column) and isinstance(term.expression, exp.Literal)
        assert term.expression.is_string
        observed.append((term.this.name, str(term.expression.this)))
    assert sorted(observed) == sorted(expected)


def _native(*compiled: CompiledSimple) -> list[list[tuple[object, ...]]]:
    assert duckdb.__version__ == "2.0.1" and version("sqlglot") == "30.40.0"
    with duckdb.connect(
        ":memory:",
        config={
            "threads": "1",
            "enable_external_access": "false",
            "autoinstall_known_extensions": "false",
            "autoload_known_extensions": "false",
        },
    ) as connection:
        connection.execute(
            "CREATE TABLE orders(day DATE, amount DECIMAL(12,2), line VARCHAR, channel VARCHAR)"
        )
        connection.executemany(
            "INSERT INTO orders VALUES (?, ?, ?, ?)",
            [
                (date(2025, 12, 31), Decimal("1000.00"), "North", "Dealer's branch"),
                (date(2026, 1, 1), Decimal("15.25"), "North", "Dealer's branch"),
                (date(2026, 1, 31), Decimal("14.75"), "North", "Dealer's branch"),
                (date(2026, 1, 12), Decimal("30.00"), "South", "Dealer's branch"),
                (date(2026, 1, 10), Decimal("8.00"), "East", "Dealer's branch"),
                (date(2026, 1, 15), None, "West", "Dealer's branch"),
                (date(2026, 1, 8), Decimal("200.00"), "North", "Retail"),
                (date(2026, 1, 9), Decimal("70.00"), "South", None),
                (date(2026, 2, 1), Decimal("1000.00"), "North", "Dealer's branch"),
            ],
        )
        connection.execute("SET lock_configuration=true")
        settings = connection.execute(
            "SELECT current_setting('enable_external_access'), "
            "current_setting('autoinstall_known_extensions'), "
            "current_setting('autoload_known_extensions'), current_setting('lock_configuration')"
        ).fetchone()
        assert settings == (False, False, False, True)
        results: list[list[tuple[object, ...]]] = []
        for item in compiled:
            cursor = connection.execute(item.rewritten.sql, dict(item.rewritten.parameters))
            description = cursor.description
            assert description is not None
            assert tuple(column[0] for column in description) == item.columns
            assert str(description[-1][1]) == "DECIMAL(38,2)"
            results.append(cursor.fetchall())
    return results


def test_checked_equalities_filter_native_metrics_and_an_unprojected_dimension() -> None:
    semantic, catalog = _context()
    panel = _spec()
    panel["widgets"][0]["query"]["where"] = [
        [_eq("orders.channel", "Dealer's branch"), _eq("orders.line", "North")]
    ]
    grouped = panel["widgets"][1]["query"]
    grouped["where"] = [[_eq("orders.channel", "Dealer's branch")]]
    grouped["order"] = [{"by": "total", "dir": "desc"}, {"by": "orders.line", "dir": "asc"}]
    grouped["limit"] = 2
    saved, (kpi, topn) = _planned(panel, semantic, catalog)
    assert json.loads(saved.canonical_json)["widgets"][0]["query"]["where"] == [
        [_eq("orders.channel", "Dealer's branch"), _eq("orders.line", "North")]
    ]
    assert kpi.columns == ("sales",) and topn.columns == ("orders__line", "total")
    _equalities(kpi, (("channel", "Dealer's branch"), ("line", "North")))
    _equalities(topn, (("channel", "Dealer's branch"),))
    limit = parse_one(topn.rewritten.sql, read="duckdb").args.get("limit")
    assert isinstance(limit, exp.Limit) and isinstance(limit.expression, exp.Literal)
    assert int(limit.expression.this) == 3 and topn.rewritten.max_rows == 2

    complete_panel = deepcopy(panel)
    complete_panel["widgets"] = complete_panel["widgets"][1:]
    complete_panel["widgets"][0]["query"]["limit"] = 4
    _, (complete,) = _planned(complete_panel, semantic, catalog)
    scalar_rows, topn_rows, complete_rows = _native(kpi, topn, complete)
    assert scalar_rows == [(Decimal("30.00"),)]
    assert isinstance(scalar_rows[0][0], Decimal)
    assert topn_rows == [
        ("North", Decimal("30.00")),
        ("South", Decimal("30.00")),
        ("East", Decimal("8.00")),
    ]
    assert complete_rows == [*topn_rows, ("West", None)]
    assert all(isinstance(row[1], Decimal) for row in topn_rows)


def test_empty_where_preserves_unfiltered_cards_and_independent_card_filters() -> None:
    semantic, catalog = _context()
    panel = _spec()
    saved, baseline = _planned(panel, semantic, catalog)
    assert all(
        widget["query"]["where"] == [] for widget in json.loads(saved.canonical_json)["widgets"]
    )
    explicit_empty = deepcopy(panel)
    for widget in explicit_empty["widgets"]:
        widget["query"]["where"] = []
    repeated, repeated_plans = _planned(explicit_empty, semantic, catalog)
    assert repeated.canonical_json == saved.canonical_json
    assert tuple((p.logical_sql, p.rewritten.sql) for p in repeated_plans) == tuple(
        (p.logical_sql, p.rewritten.sql) for p in baseline
    )
    filtered_panel = deepcopy(panel)
    filtered_panel["widgets"][0]["query"]["where"] = [
        [_eq("orders.channel", "Dealer's branch"), _eq("orders.line", "North")]
    ]
    _, filtered = _planned(filtered_panel, semantic, catalog)
    assert filtered[1].logical_sql == baseline[1].logical_sql
    assert filtered[1].rewritten.sql == baseline[1].rewritten.sql
    unfiltered_scalar, unfiltered_groups, filtered_scalar, independent_groups = _native(
        *baseline, *filtered
    )
    assert unfiltered_scalar == [(Decimal("338.00"),)]
    assert isinstance(unfiltered_scalar[0][0], Decimal)
    assert unfiltered_groups == [
        ("North", Decimal("230.00")),
        ("South", Decimal("100.00")),
        ("East", Decimal("8.00")),
        ("West", None),
    ]
    assert filtered_scalar == [(Decimal("30.00"),)]
    assert independent_groups == unfiltered_groups
