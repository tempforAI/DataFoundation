"""Ordinary optional DATE defaults in reserved metric templates."""

from datetime import date

from datafoundation.openapi.simple_metric_template import (
    bind_metric_template,
    parse_metric_template,
)
from datafoundation.semantic.simple_compile import SimpleOrder, SimpleQuery
from tests.openapi.test_simple_metric_template import _definition, _parameters


def _with_end_default(last_default: str) -> list[dict[str, object]]:
    return [
        {"name": "first", "type": "date", "required": True},
        {"name": "last", "type": "date", "required": False, "default": last_default},
    ]


def test_optional_date_boundary_uses_declared_default_only_when_omitted() -> None:
    template = parse_metric_template(
        _definition(), _with_end_default("2026-02-28"), page_size_max=50
    )
    assert template.parameters == ("first", "last")
    assert template.defaults == (("last", date(2026, 2, 28)),)
    bound = bind_metric_template(template, {"first": "2026-02-01"}, limit=50)
    assert bound == SimpleQuery("sales", ("orders.line",), date(2026, 2, 1), date(2026, 3, 1), 50)
    original = parse_metric_template(_definition(), _parameters(), page_size_max=50)
    assert original.defaults == ()
    assert bind_metric_template(
        original, {"first": "2026-02-01", "last": "2026-02-28"}, limit=50
    ) == bound
    static_definition = _definition()
    static_definition["query"]["time_range"]["from"] = "2026-02-01"
    static_template = parse_metric_template(
        static_definition, _with_end_default("2026-02-28")[1:], page_size_max=50
    )
    assert bind_metric_template(static_template, {}, limit=50) == bound


def test_explicit_date_overrides_leap_day_default_and_keeps_fixed_order() -> None:
    definition = _definition()
    definition["query"]["order"] = [
        {"by": "sales", "dir": "asc"},
        {"by": "orders.line", "dir": "desc"},
    ]
    template = parse_metric_template(definition, _with_end_default("2024-02-29"), page_size_max=50)
    order = (SimpleOrder("sales", "asc"), SimpleOrder("orders.line", "desc"))
    assert template.defaults == (("last", date(2024, 2, 29)),)
    default_bound = bind_metric_template(template, {"first": "2024-02-01"}, limit=25)
    override = bind_metric_template(
        template, {"first": "2024-02-01", "last": "2024-03-02"}, limit=25
    )
    assert default_bound == SimpleQuery(
        "sales", ("orders.line",), date(2024, 2, 1), date(2024, 3, 1), 25, order=order
    )
    assert override == SimpleQuery(
        "sales", ("orders.line",), date(2024, 2, 1), date(2024, 3, 3), 25, order=order
    )
