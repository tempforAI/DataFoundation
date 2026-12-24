from __future__ import annotations

from typing import Any

import pytest

from datafoundation.connect.http import spec
from datafoundation.connect.http.spec import SpecFailure, json_path, render, validate_spec
from datafoundation.connect.http.transport import HttpFailure


def base(**updates: Any) -> dict[str, Any]:
    return {
        "spec_version": 1,
        "base_url": "https://fixture.test",
        "auth": {"type": "none"},
        "read_endpoints": [{"key": "a", "name": "A", "method": "GET", "path": "/a"}],
        **updates,
    }


@pytest.mark.req("06:C-19")
@pytest.mark.parametrize(
    "schema,value",
    [
        ({"type": "integer"}, "1"),
        ({"enum": [1]}, True),
        ({"maxProperties": 0}, {"x": 1}),
        ({"type": "object"}, {1: "x"}),
        ({"minItems": 1}, []),
        ({"uniqueItems": True}, [1, 1]),
        ({"minLength": 1}, ""),
        ({"minimum": 1}, 0),
        ({"exclusiveMinimum": 0}, 0),
        ({"oneOf": [{"const": 1}, {"const": 1}]}, 1),
    ],
)
def test_static_keywords_fail_closed(schema: dict[str, Any], value: Any) -> None:
    with pytest.raises(SpecFailure):
        spec._validate(value, schema)
    with pytest.raises(SpecFailure):
        spec._validate({}, {}, depth=41)
    with pytest.raises(SpecFailure):
        spec._scan({}, "", set(), depth=33)


@pytest.mark.req("06:C-19")
@pytest.mark.parametrize(
    "payload",
    [
        base(base_url="https://x/?q=1"),
        base(base_url="https://x@wrong.test"),
        base(
            auth={
                "type": "oauth2_client_credentials",
                "token_url": "https://x@wrong.test",
                "client_id": "x",
                "secret": "token",
            }
        ),
        base(auth={"type": "basic", "username": "{{params.x}}", "secret": "token"}),
        base(default_headers={"bad header": "x"}),
        base(read_endpoints=[{"key": "a", "name": "A", "method": "GET", "path": "/../a"}]),
        base(
            read_endpoints=[
                {"key": "a", "name": "A", "method": "GET", "path": "/a", "body": ["{{bad()}}"]}
            ]
        ),
        base(
            read_endpoints=[
                {"key": "a", "name": "A", "method": "GET", "path": "/a"},
                {"key": "a", "name": "B", "method": "GET", "path": "/b"},
            ]
        ),
        base(test_endpoint="missing"),
    ],
)
def test_semantic_spec_rejects(payload: dict[str, Any]) -> None:
    with pytest.raises(SpecFailure):
        validate_spec(payload)


@pytest.mark.req("06:C-19")
@pytest.mark.req("06:C-26")
def test_write_endpoints_and_path_leaf_rendering() -> None:
    validate_spec(
        base(
            write_endpoints=[
                {
                    "key": "write",
                    "name": "Write",
                    "method": "POST",
                    "path": "/x/{{params.id}}",
                    "existence_check": {"path": "/x/{{params.id}}"},
                    "idempotency_header": "Idempotency-Key",
                }
            ]
        )
    )
    assert json_path({"a": [{"b": 2}]}, "$.a[0]['b']") == 2
    assert json_path({"a": []}, "$.a[1]") is None
    assert json_path(None, "$.a") is None
    with pytest.raises(HttpFailure):
        json_path({}, "$[*]")
    assert render("/{{params.id}}", {"id": "hello world"}, mode="path") == "/hello%20world"
    assert render(
        ["v={{params.id}}", {"n": "{{incremental.value}}"}], {"id": 2}, incremental=3
    ) == ["v=2", {"n": 3}]
    for value, params, mode in (
        ("x{{params.id}}", {}, "body"),
        (["{{params.id}}"], {}, "body"),
        ("/{{params.id}}", {"id": ".."}, "path"),
        ("{{params.id}}", {"id": {"x": 1}}, "query"),
    ):
        with pytest.raises(SpecFailure):
            render(value, params, mode=mode)
