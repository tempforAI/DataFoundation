from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from typing import Any, TypedDict
from uuid import UUID

import pytest
from sqlglot import exp, parse_one

from datafoundation.dashboards.simple_plan import (
    DashboardInvalid,
    check_dashboard,
    plan_dashboard,
)
from datafoundation.gateway.rewrite import CatalogEntry
from datafoundation.policy.decision import Grant, PolicyPrincipal
from datafoundation.semantic.simple_document import CheckedSimpleDocument, validate_simple_document
from tests.semantic.test_simple_document import CATALOG, NOW, PUBLISHER, _doc

ACTOR = replace(PUBLISHER, channel="dashboard")


class _CompileArgs(TypedDict):
    catalog: dict[str, CatalogEntry]
    actor: PolicyPrincipal
    grants: tuple[Grant, ...]
    now: datetime


KWARGS: _CompileArgs = dict(catalog=CATALOG, actor=ACTOR, grants=(), now=NOW)


def _semantic(*, two: bool = True) -> CheckedSimpleDocument:
    raw = _doc()
    if two:
        metric = deepcopy(raw["metrics"][0])
        metric["key"] = "total"
        metric["name"] = "Total"
        raw["metrics"].append(metric)
    return validate_simple_document(
        raw,
        catalog=CATALOG,
        publisher=ACTOR,
        features=frozenset({"df.metric.manage"}),
        grants=(),
        now=NOW,
    )


def _spec() -> dict[str, Any]:
    date_range = {"from": "2026-01-01", "to": "2026-01-31"}
    return {
        "format": 1,
        "title": "Orders",
        "filters": [{"key": "time", "type": "time_range", "name": "Time", "default": date_range}],
        "widgets": [
            {
                "id": "kpi",
                "type": "kpi",
                "title": "Sales",
                "query": {"metrics": ["sales"], "time_range": date_range},
                "use_filters": ["time"],
                "layout": {"x": 0, "y": 0, "w": 6, "h": 4},
            },
            {
                "id": "pie",
                "type": "pie",
                "title": "By line",
                "query": {
                    "metrics": ["total"],
                    "group_by": ["orders.line"],
                    "time_range": date_range,
                    "limit": 12,
                },
                "layout": {"x": 6, "y": 0, "w": 18, "h": 4},
            },
        ],
    }


def _dates(sql: str) -> set[str]:
    return {str(x.this) for x in parse_one(sql, read="duckdb").find_all(exp.Literal) if x.is_string}


def test_override_only_bound_card_and_recompile_current() -> None:
    checked = _semantic()
    saved = check_dashboard(_spec(), checked, **KWARGS)
    plans = plan_dashboard(
        saved,
        checked,
        filters={"time": {"from": "2026-03-01", "to": "2026-03-31"}},
        **KWARGS,
    )
    first, second = plans
    assert first.compiled is not None and second.compiled is not None
    assert {"2026-03-01", "2026-04-01"} <= _dates(first.compiled.logical_sql)
    assert {"2026-01-01", "2026-02-01"} <= _dates(second.compiled.logical_sql)
    assert first.compiled.columns == ("sales",)
    assert second.compiled.columns == ("orders__line", "total")
    subset = plan_dashboard(saved, checked, filters={}, widgets=("pie",), **KWARGS)
    assert subset == (plan_dashboard(saved, checked, filters={}, **KWARGS)[1],)

    current = plan_dashboard(saved, _semantic(two=False), filters={}, **KWARGS)
    assert current[0].compiled is not None
    assert current[1].compiled is None and current[1].error == "metric_unavailable"
    viewer = replace(ACTOR, user_id=UUID(int=99), account_role="member")
    denied = plan_dashboard(
        saved,
        checked,
        catalog=CATALOG,
        actor=viewer,
        grants=(),
        now=NOW,
        filters={},
    )
    assert all(p.compiled is None and p.error == "metric_unavailable" for p in denied)


@pytest.mark.parametrize(
    "problem", ["overlap", "width", "sql", "metric_count", "pie_limit", "foreign_filter", "day"]
)
def test_invalid_structure_or_metric_subset(problem: str) -> None:
    raw = _spec()
    first, second = raw["widgets"]
    if problem == "overlap":
        second["layout"]["x"] = 5
    elif problem == "width":
        second["layout"]["w"] = 19
    elif problem == "sql":
        first["query"]["sql"] = "SELECT 1"
    elif problem == "metric_count":
        first["query"]["metrics"].append("total")
    elif problem == "pie_limit":
        second["query"]["limit"] = 13
    elif problem == "foreign_filter":
        second["use_filters"] = ["missing"]
    else:
        first["query"]["time_range"] = {"from": "2026-02-30", "to": "2026-03-01"}
    with pytest.raises(DashboardInvalid, match="dashboard_spec_invalid"):
        check_dashboard(raw, _semantic(), **KWARGS)


def test_save_uses_current_actor_and_unknown_overrides_rejected() -> None:
    checked = _semantic()
    with pytest.raises(DashboardInvalid):
        check_dashboard(
            _spec(),
            checked,
            catalog={},
            actor=ACTOR,
            grants=(),
            now=NOW,
        )
    saved = check_dashboard(_spec(), checked, **KWARGS)
    with pytest.raises(DashboardInvalid):
        plan_dashboard(
            saved,
            checked,
            filters={"missing": {"from": "2026-01-01", "to": "2026-01-02"}},
            **KWARGS,
        )
    with pytest.raises(DashboardInvalid):
        plan_dashboard(saved, checked, filters={}, widgets=("missing",), **KWARGS)
    with pytest.raises(DashboardInvalid):
        plan_dashboard(
            saved,
            checked,
            catalog=CATALOG,
            actor=PUBLISHER,
            grants=(),
            now=NOW,
            filters={},
        )
