"""Ordinary fixed grouped ordering in reserved metric templates; no app identity is granted."""

from dataclasses import replace
from datetime import date
from decimal import Decimal

from sqlglot import exp, parse_one

from datafoundation.openapi.simple_metric_template import (
    SimpleMetricTemplate,
    bind_metric_template,
    parse_metric_template,
)
from datafoundation.semantic.simple_compile import SimpleOrder, SimpleQuery, compile_simple
from tests.dashboards.test_native_topn_order import _native, _order
from tests.dashboards.test_simple_plan import ACTOR, _semantic
from tests.openapi.test_simple_metric_template import _definition, _parameters
from tests.semantic.test_simple_document import CATALOG, NOW


def _ordered_template() -> SimpleMetricTemplate:
    return parse_metric_template(
        {
            "query": {
                "metrics": ["total"],
                "group_by": ["orders.line"],
                "order": [
                    {"by": "total", "dir": "asc"},
                    {"by": "orders.line", "dir": "desc"},
                ],
                "time_range": {"from": "{{first}}", "to": "{{last}}"},
                "limit": 2,
            }
        },
        _parameters(),
        page_size_max=2,
    )


def test_fixed_template_order_binds_only_the_predeclared_projected_fields() -> None:
    template = _ordered_template()
    expected = (SimpleOrder("total", "asc"), SimpleOrder("orders.line", "desc"))
    assert template.order == expected and template.parameters == ("first", "last")
    bound = bind_metric_template(
        template, {"first": "2026-01-01", "last": "2026-01-31"}, limit=2
    )
    assert bound == SimpleQuery(
        "total", ("orders.line",), date(2026, 1, 1), date(2026, 2, 1), 2, order=expected
    )
    ordinary = parse_metric_template(_definition(), _parameters(), page_size_max=50)
    assert ordinary.order == ()
    assert bind_metric_template(
        ordinary, {"first": "2026-02-01", "last": "2026-02-28"}, limit=50
    ) == SimpleQuery("sales", ("orders.line",), date(2026, 2, 1), date(2026, 3, 1), 50)


def test_fixed_template_order_uses_the_current_member_gateway_and_native_sentinel() -> None:
    query = bind_metric_template(
        _ordered_template(), {"first": "2026-01-01", "last": "2026-01-31"}, limit=2
    )
    catalog = {"raw.orders": replace(CATALOG["raw.orders"], physical=("memory", "main", "orders"))}
    compiled = compile_simple(
        _semantic(), query, catalog=catalog, actor=ACTOR, grants=(), now=NOW
    )
    assert compiled.columns == ("orders__line", "total")
    assert compiled.rewritten.datasets == ("raw.orders",)
    assert not any(compiled.rewritten.output_masks) and not compiled.rewritten.visible_relations
    assert compiled.rewritten.max_rows == 2
    assert _order(compiled) == (("total", False, False), ("orders__line", True, False))
    limit = parse_one(compiled.rewritten.sql, read="duckdb").args.get("limit")
    assert isinstance(limit, exp.Limit) and isinstance(limit.expression, exp.Literal)
    assert int(limit.expression.this) == 3
    rows = _native(compiled)
    # The third native row is the existing gateway's sentinel, not a client response.
    assert rows == [
        ("East", Decimal("8.00")),
        ("South", Decimal("30.00")),
        ("North", Decimal("30.00")),
    ]
    assert all(isinstance(row[1], Decimal) for row in rows)
