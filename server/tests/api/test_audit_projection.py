"""Response projections must not turn historical JSON into raw audit payloads."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from datafoundation.api.audit_routes import _inherits, _metadata, _objects, _range, router
from datafoundation.api.errors import ApiError
from datafoundation.api.export_openapi import build_app, page_schema
from datafoundation.api.routes import validate_registry


def test_audit_projection_and_contract() -> None:
    assert _objects(
        '[{"column":"secret","rule":"hidden"},{"column":"code","rule":"mask","raw":"sensitive"}]',
        ("column", "rule"),
        columns=True,
    ) == [{"column": "code", "rule": "mask"}]
    assert _objects('{"not":"an array"}', ("column",)) == []
    assert _objects("invalid", ("column",)) == []
    assert _inherits(
        json.dumps([{"mode": "set", "size": 3, "dataset": "raw.items", "keys": ["private"]}])
    ) == [{"mode": "set", "size": 3, "dataset": "raw.items", "object": ""}]
    assert _metadata('{"version":3,"password":"private","raw":"secret","params":{"x":1}}') == {
        "version": 3
    }
    assert _metadata("[]") is None
    app = build_app([router])
    assert validate_registry(app) == 5
    schema = page_schema(app)
    assert set(schema["paths"]) == {
        "/api/v1/audit/access",
        "/api/v1/audit/access/{id}",
        "/api/v1/audit/operations",
        "/api/v1/audit/integrity",
        "/api/v1/audit/exports",
    }
    detail = schema["components"]["schemas"]["AccessDetail"]["properties"]
    assert "sql_text" in detail and "tool_arguments" not in detail and "rewritten_sql" not in detail


def test_explicit_bounded_window() -> None:
    start = datetime(2026, 12, 1, tzinfo=UTC)
    _range(start, start + timedelta(days=31))
    for end in (
        start,
        start - timedelta(seconds=1),
        start + timedelta(days=31, seconds=1),
        start.replace(tzinfo=None),
    ):
        with pytest.raises(ApiError, match="bad_request"):
            _range(start, end)
