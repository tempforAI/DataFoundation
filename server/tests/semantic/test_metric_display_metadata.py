"""Metric display metadata is descriptive and does not alter a numeric result plan."""

import json
from datetime import date

import pytest

from datafoundation.semantic.simple_compile import SimpleQuery, compile_simple
from datafoundation.semantic.simple_document import SimpleDocument
from tests.semantic.test_simple_document import CATALOG, NOW, PUBLISHER, _doc, _validate


@pytest.mark.parametrize(
    "display",
    [
        {"type": "number", "decimals": 6},
        {"type": "percent", "decimals": 1},
        {"type": "currency", "decimals": 2, "currency": "CNY"},
        {"type": "duration", "decimals": 0},
    ],
    ids=["number", "percent", "currency", "duration"],
)
def test_metric_display_metadata_round_trip(display: dict[str, str | int]) -> None:
    raw = _doc()
    original = _validate(raw)
    fields = {
        "format": display,
        "tags": ["设备", "可靠性"],
        "desired_direction": "lower_is_better",
    }
    raw["metrics"][0].update(fields)
    checked = _validate(raw)
    emitted = json.loads(checked.canonical_json)
    assert {key: emitted["metrics"][0][key] for key in fields} == fields
    assert _validate(emitted) == checked
    assert checked.bindings == original.bindings
    query = SimpleQuery("sales", ("orders.line",), date(2026, 1, 1), date(2026, 2, 1))
    before = compile_simple(original, query, catalog=CATALOG, actor=PUBLISHER, grants=(), now=NOW)
    after = compile_simple(checked, query, catalog=CATALOG, actor=PUBLISHER, grants=(), now=NOW)
    assert after == before


def test_default_display_metadata_preserves_legacy_bytes() -> None:
    raw = _doc()
    original = _validate(raw)
    view = SimpleDocument.model_validate_json(original.canonical_json).metrics[0]
    assert (view.format.type, view.format.decimals) == ("number", 2)
    assert view.tags == [] and view.desired_direction == "neutral"
    declared = {
        "format": {"type": "number", "decimals": 2},
        "tags": [],
        "desired_direction": "neutral",
    }
    assert declared.keys().isdisjoint(json.loads(original.canonical_json)["metrics"][0])
    raw["metrics"][0].update(declared)
    assert _validate(raw) == original
