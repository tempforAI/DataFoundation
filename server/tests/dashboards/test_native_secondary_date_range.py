"""Ordinary checked secondary DATE ranges reuse the current dashboard and gateway."""

import json
from copy import deepcopy
from dataclasses import replace
from datetime import date
from decimal import Decimal
from importlib.metadata import version
from uuid import UUID

import duckdb
from sqlglot import exp, parse_one

from datafoundation.gateway.rewrite import CatalogEntry
from datafoundation.policy.decision import ColumnSpec
from datafoundation.semantic.simple_compile import CompiledSimple
from datafoundation.semantic.simple_document import CheckedSimpleDocument, validate_simple_document
from tests.dashboards.test_native_category_equalities import _planned
from tests.dashboards.test_native_category_membership import _in
from tests.dashboards.test_simple_plan import ACTOR, _spec
from tests.semantic.test_simple_document import CATALOG, NOW, _doc


def _settled_context() -> tuple[CheckedSimpleDocument, dict[str, CatalogEntry]]:
    entry = CATALOG["raw.orders"]
    dataset = replace(
        entry.dataset,
        columns=(
            *entry.dataset.columns,
            ColumnSpec(
                UUID(int=8), "settled_day", "settled_day", "DATE", "public", semantic_type="time"
            ),
        ),
    )
    catalog = {"raw.orders": replace(entry, dataset=dataset, physical=("memory", "main", "orders"))}
    raw = _doc()
    raw["semantic_models"][0]["dimensions"].append(
        {
            "key": "settled_day",
            "name": "Settled day",
            "type": "time",
            "column": "settled_day",
            "time": {"granularity": "day", "stored_as": "local"},
        }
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
    assert all(
        ("orders.settled_day", UUID(int=8)) in binding.dimensions for binding in checked.bindings
    )
    return checked, catalog


def _range(start: str, end: str) -> dict[str, str | dict[str, str]]:
    return {
        "left": "orders.settled_day",
        "op": "in_range",
        "value": {"from": start, "to": end},
    }


def _bounds(compiled: CompiledSimple, start: str, end: str) -> None:
    statement = parse_one(compiled.logical_sql, read="duckdb")
    actual: list[tuple[str, str, str]] = []
    for side, operator in (("start", exp.GTE), ("end", exp.LT)):
        for predicate in statement.find_all(operator):
            assert isinstance(predicate.this, exp.Column)
            bound = predicate.expression
            assert isinstance(bound, exp.Cast) and bound.to.this == exp.DataType.Type.DATE
            assert isinstance(bound.this, exp.Literal) and bound.this.is_string
            actual.append((predicate.this.name, side, str(bound.this.this)))
    assert sorted(actual) == sorted(
        [
            ("day", "start", "2026-01-01"),
            ("day", "end", "2026-02-01"),
            ("settled_day", "start", start),
            ("settled_day", "end", end),
        ]
    )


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
            "CREATE TABLE orders(day DATE, amount DECIMAL(12,2), line VARCHAR, settled_day DATE)"
        )
        connection.executemany(
            "INSERT INTO orders VALUES (?, ?, ?, ?)",
            [
                (date(2025, 12, 31), Decimal("1000.00"), "North", date(2026, 2, 1)),
                (date(2026, 1, 1), Decimal("15.25"), "North", date(2026, 2, 1)),
                (date(2026, 1, 31), Decimal("14.75"), "North", date(2026, 2, 28)),
                (date(2026, 1, 12), Decimal("30.00"), "South", date(2026, 2, 15)),
                (date(2026, 1, 19), None, "West", date(2026, 2, 28)),
                (date(2026, 1, 10), Decimal("200.00"), "North", date(2026, 1, 31)),
                (date(2026, 1, 15), Decimal("300.00"), "South", date(2026, 3, 1)),
                (date(2026, 1, 18), Decimal("70.00"), "South", None),
                (date(2026, 2, 1), Decimal("1000.00"), "North", date(2026, 2, 15)),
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


def test_checked_secondary_date_range_keeps_primary_window_and_native_topn() -> None:
    semantic, catalog = _settled_context()
    panel = _spec()
    window = _range("2026-02-01", "2026-02-28")
    panel["widgets"][0]["query"]["where"] = [[window]]
    grouped = panel["widgets"][1]["query"]
    grouped["where"] = [[window]]
    grouped["order"] = [{"by": "total", "dir": "desc"}, {"by": "orders.line", "dir": "asc"}]
    grouped["limit"] = 2
    saved, (kpi, topn) = _planned(panel, semantic, catalog)
    assert json.loads(saved.canonical_json)["widgets"][0]["query"]["where"] == [[window]]
    assert kpi.columns == ("sales",) and topn.columns == ("orders__line", "total")
    _bounds(kpi, "2026-02-01", "2026-03-01")
    _bounds(topn, "2026-02-01", "2026-03-01")
    limit = parse_one(topn.rewritten.sql, read="duckdb").args.get("limit")
    assert isinstance(limit, exp.Limit) and isinstance(limit.expression, exp.Literal)
    assert int(limit.expression.this) == 3 and topn.rewritten.max_rows == 2
    scalar, groups = _native(kpi, topn)
    assert scalar == [(Decimal("60.00"),)]
    assert isinstance(scalar[0][0], Decimal)
    assert groups == [
        ("North", Decimal("30.00")),
        ("South", Decimal("30.00")),
        ("West", None),
    ]
    assert all(isinstance(row[1], Decimal) for row in groups[:2])


def test_secondary_single_day_and_mixed_membership_keep_other_card_independent() -> None:
    semantic, catalog = _settled_context()
    panel = _spec()
    _, baseline = _planned(panel, semantic, catalog)

    single_panel = deepcopy(panel)
    single_panel["widgets"][0]["query"]["where"] = [[_range("2026-02-28", "2026-02-28")]]
    _, single = _planned(single_panel, semantic, catalog)
    _bounds(single[0], "2026-02-28", "2026-03-01")

    mixed_panel = deepcopy(panel)
    mixed_panel["widgets"][0]["query"]["where"] = [
        [_range("2026-02-01", "2026-02-28"), _in("orders.line", "North", "West")]
    ]
    _, mixed = _planned(mixed_panel, semantic, catalog)
    _bounds(mixed[0], "2026-02-01", "2026-03-01")
    for pair in (single, mixed):
        assert pair[1].logical_sql == baseline[1].logical_sql
        assert pair[1].rewritten.sql == baseline[1].rewritten.sql

    scalar, groups, one_day, both, independent = _native(*baseline, single[0], *mixed)
    assert scalar == [(Decimal("630.00"),)]
    assert groups == [
        ("South", Decimal("400.00")),
        ("North", Decimal("230.00")),
        ("West", None),
    ]
    assert one_day == [(Decimal("14.75"),)]
    assert both == [(Decimal("30.00"),)]
    assert independent == groups
    assert all(isinstance(row[0][0], Decimal) for row in (scalar, one_day, both))
