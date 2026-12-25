"""Pure reserved P3-07 input atoms; no tool calls or execution."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from uuid import uuid4

import pytest

from datafoundation.bridge.tools.semantic_inputs import (
    SemanticInputInvalid,
    simple_query_input,
    unavailable_draft,
)
from datafoundation.bridge.tools.service import Caller
from datafoundation.policy.decision import PolicyPrincipal

_NOW = datetime(2026, 12, 25, tzinfo=UTC)


def _identity() -> tuple[Caller, PolicyPrincipal]:
    tenant, user = uuid4(), uuid4()
    caller = Caller(
        tenant,
        uuid4(),
        user,
        uuid4(),
        uuid4(),
        "metric_query",
        exp=int(_NOW.timestamp()) + 120,
        client_id=uuid4(),
    )
    return caller, PolicyPrincipal(tenant, "member", "agent", user_id=user)


def _request() -> dict[str, object]:
    return {
        "metrics": ["downtime_hours"],
        "group_by": ["equipment.line"],
        "from": "2026-12-01",
        "to": "2026-12-31",
        "limit": 40,
    }


def test_exact_supported_query_has_exclusive_end_and_no_execution() -> None:
    caller, actor = _identity()
    result = simple_query_input(caller, actor, _request(), now=_NOW)
    assert result.metric == "downtime_hours"
    assert result.dimensions == ("equipment.line",)
    assert (result.start, result.end, result.max_rows) == (date(2026, 12, 1), date(2027, 1, 1), 40)


@pytest.mark.parametrize(
    "change",
    [
        {"metrics": ["中文名"]},
        {"metrics": ["a", "b"]},
        {"time_range": "本月"},
        {"group_by": ["equipment.line", "equipment.line"]},
        {"compare": "yoy"},
        {"where": [{"dimension": "equipment.line", "op": "eq", "value": "A"}]},
        {"grain": "month"},
        {"sql": "synthetic"},
        {"user_id": "synthetic"},
    ],
)
def test_unimplemented_semantics_and_identity_arguments_fail_closed(
    change: dict[str, object],
) -> None:
    caller, actor = _identity()
    with pytest.raises(SemanticInputInvalid, match="metric_query_unsupported"):
        simple_query_input(caller, actor, _request() | change, now=_NOW)


@pytest.mark.parametrize(
    "change",
    [
        {"limit": True},
        {"limit": 201},
        {"from": "2026-02-30"},
        {"to": "9999-12-31"},
        {"from": "2027-01-01"},
        {"to": "2026-12-31T00:00:00Z"},
    ],
)
def test_invalid_range_and_limit(change: dict[str, object]) -> None:
    caller, actor = _identity()
    with pytest.raises(SemanticInputInvalid, match="metric_query_invalid"):
        simple_query_input(caller, actor, _request() | change, now=_NOW)


def test_current_identity_agreement_and_no_dashboard_channel_substitution() -> None:
    caller, actor = _identity()
    for wrong in (
        replace(actor, user_id=uuid4()),
        replace(actor, tenant_id=uuid4()),
        replace(actor, channel="dashboard"),
        replace(actor, kind="app"),
    ):
        with pytest.raises(SemanticInputInvalid, match="unauthorized"):
            simple_query_input(caller, wrong, _request(), now=_NOW)
    with pytest.raises(SemanticInputInvalid, match="unauthorized"):
        simple_query_input(replace(caller, exp=int(_NOW.timestamp())), actor, _request(), now=_NOW)


@pytest.mark.parametrize("tool", ["metric_draft", "dashboard_draft"])
def test_no_package_or_link_is_invented(tool: str) -> None:
    caller, actor = _identity()
    with pytest.raises(SemanticInputInvalid, match="semantic_draft_unavailable"):
        unavailable_draft(replace(caller, name=tool), actor, now=_NOW, tool=tool)
