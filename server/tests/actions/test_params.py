from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest

from datafoundation.actions.params import (
    ActionFailure,
    idem,
    masked,
    params_validate,
    schema_validate,
    summary,
)


def schema(**properties: Any) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False, "properties": properties}


@pytest.mark.req("06:C-31")
def test_params_defaults_mask_and_confirmation() -> None:
    s = schema(
        order={"type": "string", "maxLength": 20, "pattern": "^A[0-9]{4,12}$"},
        private={"type": "string", "maxLength": 20, "x-df-sensitive": True},
        count={"type": "integer", "minimum": 1, "maximum": 10, "default": 2},
        batch={
            "type": "array",
            "maxItems": 2,
            "items": {"type": "string", "maxLength": 10, "x-df-sensitive": True},
        },
        flag={"type": "boolean"},
        price={"type": "number"},
    )
    s["required"] = ["order", "private"]
    p = params_validate(
        s,
        {
            "order": "A1234",
            "private": "fixture-secret",
            "batch": ["one"],
            "flag": True,
            "price": 1.5,
        },
    )
    assert p["count"] == 2
    assert masked(s, p)["private"] == masked(s, p)["batch"] == "***"
    assert (
        summary("Ship {{params.order}} {{params.private}} {{affected_rows}}", s, p, 1)
        == "Ship A1234 *** 1"
    )
    action = uuid4()
    assert idem(action, 1, "ship:{{params.order}}", s, p) == "ship:A1234"
    assert idem(action, 1, "", s, p) == idem(action, 1, "", s, dict(reversed(list(p.items()))))
    with pytest.raises(ActionFailure):
        idem(action, 1, "{{params.private}}", s, p)


@pytest.mark.req("06:C-31")
@pytest.mark.security
@pytest.mark.parametrize(
    "property_def",
    [
        {"type": "string"},
        {"type": "string", "maxLength": 2000},
        {"type": "string", "maxLength": 10, "pattern": "(a+)+"},
        {"type": "string", "maxLength": 10, "pattern": "[a]{1,99}[a]{1,99}"},
        {"type": "string", "maxLength": 10, "format": "uri"},
        {"type": "object"},
        {"type": "integer", "items": {}},
        {"type": "array", "items": {"type": "integer"}},
        {"type": "array", "maxItems": 2, "items": {"type": "array"}},
        {"type": "integer", "minimum": "bad"},
        {"type": "integer", "enum": []},
        {"type": "integer", "x-df-sensitive": "true"},
        {"type": "integer", "default": "wrong"},
    ],
)
def test_invalid_parameter_schema(property_def: dict[str, Any]) -> None:
    with pytest.raises(ActionFailure, match="validation_failed"):
        schema_validate(schema(value=property_def), 2)


@pytest.mark.req("06:C-31")
@pytest.mark.parametrize(
    "property_def,value",
    [
        ({"type": "string", "maxLength": 3}, "long"),
        ({"type": "string", "maxLength": 3}, "x\x00"),
        ({"type": "string", "maxLength": 3, "pattern": "^a$"}, "b"),
        ({"type": "integer"}, True),
        ({"type": "integer", "minimum": 1}, 0),
        ({"type": "number"}, float("nan")),
        ({"type": "boolean"}, "true"),
        ({"type": "integer", "enum": [1]}, 2),
        ({"type": "integer", "const": 1}, 2),
        ({"type": "array", "maxItems": 1, "items": {"type": "integer"}}, [1, 2]),
        ({"type": "string", "maxLength": 30, "format": "date"}, "not-date"),
        ({"type": "string", "maxLength": 30, "format": "date-time"}, "2026-12-24T12:00:00"),
        ({"type": "string", "maxLength": 30, "format": "email"}, "invalid"),
    ],
)
def test_invalid_parameter_values(property_def: dict[str, Any], value: Any) -> None:
    with pytest.raises(ActionFailure, match="action_params_invalid"):
        params_validate(schema(value=property_def), {"value": value})


@pytest.mark.req("06:C-31")
def test_schema_top_level_required_and_template_failures() -> None:
    for invalid_schema in (
        {"type": "object"},
        {"type": "object", "additionalProperties": False, "required": ["missing"]},
        schema(**{"bad key": {"type": "integer"}}),
    ):
        with pytest.raises(ActionFailure):
            schema_validate(invalid_schema)
    s: dict[str, Any] = schema(x={"type": "string", "maxLength": 1000})
    s["required"] = ["x"]
    for p in ({}, {"y": 1}):
        with pytest.raises(ActionFailure):
            params_validate(s, p)
    assert summary("{{params.x}}", s, {"x": "a\n\rb"}, None) == "ab"
    assert summary("{{affected_rows}}", s, {"x": "a"}, None) == "未知"
    with pytest.raises(ActionFailure):
        summary("{{bad()}}", s, {"x": "a"}, None)
    with pytest.raises(ActionFailure):
        summary("{{params.y}}", s, {"x": "a"}, None)
    with pytest.raises(ActionFailure):
        idem(uuid4(), 1, "{{affected_rows}}", s, {"x": "a"})
    with pytest.raises(ActionFailure):
        idem(uuid4(), 1, "{{params.x}}", s, {"x": "a" * 201})
