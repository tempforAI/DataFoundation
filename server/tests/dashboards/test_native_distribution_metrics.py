"""Native direct-distribution metrics use the existing dashboard and gateway path."""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from importlib.metadata import version
from typing import Literal

import duckdb
from sqlglot import exp, parse_one

from datafoundation.dashboards.simple_plan import check_dashboard, plan_dashboard
from datafoundation.semantic.simple_document import validate_simple_document
from tests.dashboards.test_simple_plan import ACTOR, _spec
from tests.semantic.test_simple_document import CATALOG, NOW, _doc


def _assert_native_metric(aggregation: Literal["median", "percentile"], expected: Decimal) -> None:
    assert duckdb.__version__ == "2.0.1"
    assert version("sqlglot") == "30.40.0"
    catalog = {"raw.orders": replace(CATALOG["raw.orders"], physical=("memory", "main", "orders"))}
    raw = _doc()
    measure = raw["semantic_models"][0]["measures"][0]
    measure["agg"] = aggregation
    if aggregation == "percentile":
        measure["percentile"] = 75.0
    raw["metrics"][0]["description"] = "Direct order amount distribution in the selected date range"
    semantic = validate_simple_document(
        raw,
        catalog=catalog,
        publisher=ACTOR,
        features=frozenset({"df.metric.manage"}),
        grants=(),
        now=NOW,
    )
    panel = _spec()
    panel["widgets"] = panel["widgets"][:1]
    saved = check_dashboard(panel, semantic, catalog=catalog, actor=ACTOR, grants=(), now=NOW)
    plans = plan_dashboard(
        saved,
        semantic,
        catalog=catalog,
        actor=ACTOR,
        grants=(),
        now=NOW,
        filters={},
    )
    assert len(plans) == 1 and plans[0].widget == "kpi" and plans[0].error is None
    compiled = plans[0].compiled
    assert compiled is not None and compiled.columns == ("sales",)
    query = compiled.rewritten
    assert query.datasets == ("raw.orders",)
    assert not any(query.output_masks) and not query.visible_relations

    logical = parse_one(compiled.logical_sql, read="duckdb")
    actual = logical.expressions[0].this
    if aggregation == "median":
        template = parse_one('MEDIAN("amount")', read="duckdb")
        assert type(actual) is exp.Median and actual == template
    else:
        template = parse_one('QUANTILE_CONT("amount", 0.750)', read="duckdb")
        assert type(template) is exp.PercentileCont
        assert type(actual) is exp.PercentileCont and actual == template
        assert template.this == exp.column("amount", quoted=True)
        assert isinstance(template.expression, exp.Literal)
        assert Decimal(str(template.expression.this)) == Decimal("0.75")
    dates = {item.this for item in logical.find_all(exp.Literal) if item.is_string}
    assert dates == {"2026-01-01", "2026-02-01"}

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
                (date(2025, 12, 31), Decimal("999.99"), "North"),
                (date(2026, 1, 1), Decimal("10.20"), "North"),
                (date(2026, 1, 10), Decimal("20.40"), "South"),
                (date(2026, 1, 15), None, "North"),
                (date(2026, 1, 20), Decimal("40.80"), "South"),
                (date(2026, 1, 31), Decimal("80.40"), "North"),
                (date(2026, 2, 1), Decimal("888.88"), "South"),
            ],
        )
        connection.execute("SET lock_configuration=true")
        settings = connection.execute(
            "SELECT current_setting('enable_external_access'), "
            "current_setting('autoinstall_known_extensions'), "
            "current_setting('autoload_known_extensions'), current_setting('lock_configuration')"
        ).fetchone()
        assert settings == (False, False, False, True)
        cursor = connection.execute(query.sql, dict(query.parameters))
        description = cursor.description
        assert description is not None
        assert tuple(column[0] for column in description) == compiled.columns
        rows = cursor.fetchall()

    assert len(rows) == 1 and len(rows[0]) == 1
    value = rows[0][0]
    print(
        f"Native {aggregation}: engine type {description[0][1]}; "
        f"Python type {type(value).__name__}; synthetic value {value}."
    )
    assert isinstance(value, Decimal)
    assert value == expected


def test_native_median_uses_direct_decimal_metric() -> None:
    _assert_native_metric("median", Decimal("30.60"))


def test_native_percentile_uses_continuous_direct_decimal_metric() -> None:
    _assert_native_metric("percentile", Decimal("50.70"))
