from copy import deepcopy
from datetime import date
from typing import Any

import pytest

from datafoundation.openapi.simple_metric_template import (
    TemplateInvalid,
    bind_metric_template,
    parse_metric_template,
)
from datafoundation.semantic.simple_compile import SimpleQuery


def _definition() -> dict[str, Any]:
    return {
        "query": {
            "metrics": ["sales"],
            "group_by": ["orders.line"],
            "time_range": {"from": "{{first}}", "to": "{{last}}"},
            "limit": 100,
        }
    }


def _parameters() -> list[dict[str, object]]:
    return [{"name": k, "type": "date", "required": True} for k in ("first", "last")]


def test_exact_typed_dates_and_inclusive_contract() -> None:
    template = parse_metric_template(_definition(), _parameters(), page_size_max=50)
    bound = bind_metric_template(
        template,
        {"first": "2026-02-01", "last": "2026-02-28"},
        limit=50,
    )
    assert bound == SimpleQuery("sales", ("orders.line",), date(2026, 2, 1), date(2026, 3, 1), 50)


@pytest.mark.parametrize(
    "case", ["dynamic_metric", "dynamic_dimension", "missing", "unused", "relative", "extra"]
)
def test_structural_unsupported_or_inconsistent(case: str) -> None:
    definition, params = deepcopy(_definition()), _parameters()
    q = definition["query"]
    if case == "dynamic_metric":
        q["metrics"] = ["{{first}}"]
    elif case == "dynamic_dimension":
        q["group_by"] = ["{{first}}"]
    elif case == "missing":
        params.pop()
    elif case == "unused":
        q["time_range"]["from"] = "2026-02-01"
    elif case == "relative":
        q["time_range"]["from"] = "last_month"
    else:
        q["grain"] = "month"
    with pytest.raises(TemplateInvalid):
        parse_metric_template(definition, params)


def test_bad_date_unknown_param_or_unproved_pagination() -> None:
    template = parse_metric_template(_definition(), _parameters())
    valid = {"first": "2026-02-01", "last": "2026-02-28"}
    for params in (
        {"first": "2026-02-30", "last": "2026-02-28"},
        {"first": "2026-03-01", "last": "2026-02-28"},
        {**valid, "extra": "2026-01-01"},
    ):
        with pytest.raises(TemplateInvalid):
            bind_metric_template(template, params, limit=100)
    with pytest.raises(TemplateInvalid):
        bind_metric_template(template, valid, limit=101)
    with pytest.raises(TemplateInvalid):
        bind_metric_template(template, valid, limit=100, offset=1)
