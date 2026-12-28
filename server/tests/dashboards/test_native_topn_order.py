"""Normal grouped metric TopN uses projected aliases and the existing gateway."""

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal
from importlib.metadata import version

import duckdb
from sqlglot import exp, parse_one

from datafoundation.dashboards.simple_plan import check_dashboard, plan_dashboard
from datafoundation.semantic.simple_compile import CompiledSimple
from tests.dashboards.test_simple_plan import ACTOR, _semantic, _spec
from tests.semantic.test_simple_document import CATALOG, NOW


def _grouped(order: list[dict[str, str]] | None = None, *, limit: int = 4) -> CompiledSimple:
    catalog = {"raw.orders": replace(CATALOG["raw.orders"], physical=("memory", "main", "orders"))}
    semantic = _semantic()
    panel = _spec()
    panel["widgets"] = panel["widgets"][1:]
    panel["widgets"][0]["type"] = "table"
    panel["widgets"][0]["query"]["limit"] = limit
    if order is not None:
        panel["widgets"][0]["query"]["order"] = order
    saved = check_dashboard(panel, semantic, catalog=catalog, actor=ACTOR, grants=(), now=NOW)
    assert json.loads(saved.canonical_json)["widgets"][0]["query"]["order"] == (order or [])
    plans = plan_dashboard(
        saved, semantic, catalog=catalog, actor=ACTOR, grants=(), now=NOW, filters={}
    )
    assert len(plans) == 1 and plans[0].widget == "pie" and plans[0].error is None
    compiled = plans[0].compiled
    assert compiled is not None and compiled.columns == ("orders__line", "total")
    assert compiled.rewritten.datasets == ("raw.orders",)
    assert not any(compiled.rewritten.output_masks) and not compiled.rewritten.visible_relations
    assert compiled.rewritten.max_rows == limit
    rewritten = parse_one(compiled.rewritten.sql, read="duckdb")
    limit_node = rewritten.args.get("limit")
    assert isinstance(limit_node, exp.Limit)
    assert isinstance(limit_node.expression, exp.Literal)
    assert int(limit_node.expression.this) == limit + 1
    return compiled


def _order(compiled: CompiledSimple) -> tuple[tuple[str, bool, bool], ...]:
    ordering = parse_one(compiled.logical_sql, read="duckdb").args.get("order")
    assert isinstance(ordering, exp.Order)
    actual = []
    for item in ordering.expressions:
        assert isinstance(item, exp.Ordered) and isinstance(item.this, exp.Column)
        desc, nulls_first = item.args.get("desc"), item.args.get("nulls_first")
        assert type(desc) is bool and type(nulls_first) is bool
        actual.append((item.this.name, desc, nulls_first))
    return tuple(actual)


def _native(compiled: CompiledSimple) -> list[tuple[object, ...]]:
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
        connection.execute("CREATE TABLE orders(day DATE, amount DECIMAL(12,2), line VARCHAR)")
        connection.executemany(
            "INSERT INTO orders VALUES (?, ?, ?)",
            [
                (date(2025, 12, 31), Decimal("1000.00"), "Before"),
                (date(2026, 1, 1), Decimal("10.00"), "North"),
                (date(2026, 1, 12), Decimal("20.00"), "North"),
                (date(2026, 1, 1), Decimal("15.00"), "South"),
                (date(2026, 1, 31), Decimal("15.00"), "South"),
                (date(2026, 1, 10), Decimal("8.00"), "East"),
                (date(2026, 1, 15), None, "West"),
                (date(2026, 2, 1), Decimal("1000.00"), "After"),
            ],
        )
        connection.execute("SET lock_configuration=true")
        settings = connection.execute(
            "SELECT current_setting('enable_external_access'), "
            "current_setting('autoinstall_known_extensions'), "
            "current_setting('autoload_known_extensions'), current_setting('lock_configuration')"
        ).fetchone()
        assert settings == (False, False, False, True)
        query = compiled.rewritten
        cursor = connection.execute(query.sql, dict(query.parameters))
        description = cursor.description
        assert description is not None
        assert tuple(column[0] for column in description) == compiled.columns
        assert str(description[1][1]) == "DECIMAL(38,2)"
        return cursor.fetchall()


def test_default_grouped_metric_orders_by_value_and_keeps_null_last() -> None:
    compiled = _grouped()
    assert _order(compiled) == (("total", True, False),)
    rows = _native(compiled)
    assert len(rows) == 4
    # Equal amounts have no implicit secondary order in the contract.
    assert set(rows[:2]) == {("North", Decimal("30.00")), ("South", Decimal("30.00"))}
    assert rows[2:] == [("East", Decimal("8.00")), ("West", None)]
    assert all(isinstance(row[1], Decimal) for row in rows[:3])

    semantic = _semantic()
    scalar_panel = _spec()
    scalar_panel["widgets"] = scalar_panel["widgets"][:1]
    scalar = check_dashboard(
        scalar_panel, semantic, catalog=CATALOG, actor=ACTOR, grants=(), now=NOW
    )
    assert json.loads(scalar.canonical_json)["widgets"][0]["query"]["order"] == []
    (plan,) = plan_dashboard(
        scalar, semantic, catalog=CATALOG, actor=ACTOR, grants=(), now=NOW, filters={}
    )
    assert plan.compiled is not None
    assert parse_one(plan.compiled.logical_sql, read="duckdb").args.get("order") is None


def test_explicit_metric_and_dimension_order_precedes_the_topn_sentinel() -> None:
    descending = _grouped(
        [{"by": "total", "dir": "desc"}, {"by": "orders.line", "dir": "asc"}], limit=2
    )
    assert _order(descending) == (("total", True, False), ("orders__line", False, False))
    assert _native(descending) == [
        ("North", Decimal("30.00")),
        ("South", Decimal("30.00")),
        ("East", Decimal("8.00")),
    ]

    ascending = _grouped(
        [{"by": "total", "dir": "asc"}, {"by": "orders.line", "dir": "desc"}]
    )
    assert _order(ascending) == (("total", False, False), ("orders__line", True, False))
    assert _native(ascending) == [
        ("East", Decimal("8.00")),
        ("South", Decimal("30.00")),
        ("North", Decimal("30.00")),
        ("West", None),
    ]
