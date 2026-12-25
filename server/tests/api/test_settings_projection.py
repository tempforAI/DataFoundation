"""Only executed channel limits are writable; connection projections do not expose secrets."""

import pytest
from pydantic import ValidationError

from datafoundation.api.errors import ApiError
from datafoundation.api.export_openapi import build_app, page_schema
from datafoundation.api.routes import validate_registry
from datafoundation.api.settings_routes import (
    LimitInput,
    _failure_code,
    _hostname,
    _updated,
    _view,
    router,
)


def test_actual_limit_contract() -> None:
    app = build_app([router])
    assert validate_registry(app) == 4
    assert set(page_schema(app)["paths"]) == {
        "/api/v1/settings/limits",
        "/api/v1/settings/usage",
        "/api/v1/system/connection",
    }
    old = {"agent": {"max_rows": 100}, "sql": {"max_rows": 500, "concurrency_per_member": 1}}
    updated = _updated(
        old,
        LimitInput.model_validate({"tenant": {"web": {"max_rows": 20}, "sql": {"max_rows": 2}}}),
    )
    assert updated == {"agent": {"max_rows": 100}, "web": {"max_rows": 20}, "sql": {"max_rows": 2}}
    view = _view(updated, 180)
    assert view.unsupported_existing and view.tenant["agent"] is not None
    assert (
        view.editable_channels == ["web", "sql", "export"] and view.platform["web"].max_rows == 20
    )
    with pytest.raises(ApiError, match="validation_failed"):
        _updated(old, LimitInput.model_validate({"tenant": {"web": {"max_rows": 21}}}))
    for invalid in (
        {"web": {"max_rows": True}},
        {"sql": {"concurrency_per_member": 1}},
        {"dashboard": {"max_rows": 1}},
        {"agent": {"max_rows": 1}},
    ):
        with pytest.raises(ValidationError):
            LimitInput.model_validate({"tenant": invalid})
    assert _hostname("https://name:SECRET@main.example.test/a?token=SECRET") == "main.example.test"
    assert _hostname("not-a-url") is None and _failure_code("SECRET") == "recorded_failure"
