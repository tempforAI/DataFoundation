"""Unit verification of strict projection and route contract, without guessing jobs."""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from datafoundation.api.export_openapi import build_app, page_schema
from datafoundation.api.routes import validate_registry
from datafoundation.api.work_routes import ReadInput, _notification_text, _progress, router


def test_work_public_contract_and_safe_progress() -> None:
    app = build_app([router])
    assert validate_registry(app) == 5
    schema = page_schema(app)
    assert set(schema["paths"]) == {
        "/api/v1/jobs",
        "/api/v1/jobs/{id}",
        "/api/v1/jobs/{id}/cancel",
        "/api/v1/notifications",
        "/api/v1/notifications/read",
    }
    fields = schema["components"]["schemas"]["JobView"]["properties"]
    assert "payload" not in fields and "locked_by" not in fields
    progress = _progress('{"done":2,"total":3,"unit":"rows","secret":"not public"}')
    assert progress is not None and progress.model_dump() == {"done": 2, "total": 3, "unit": "rows"}
    for invalid in (
        {"done": 4, "total": 3, "unit": "rows"},
        {"done": True, "total": 3, "unit": "rows"},
        {"done": 1, "total": 3, "unit": "sensitive"},
        "bad",
    ):
        assert _progress(invalid) is None
    assert "DO-NOT-COPY" not in _notification_text("Authorization: Bearer DO-NOT-COPY", 2000)


def test_read_notification_strict_xor() -> None:
    id = uuid4()
    assert ReadInput.model_validate({"ids": [str(id)]}).ids == [id]
    assert ReadInput.model_validate({"all": True}).all is True
    invalid_inputs: tuple[object, ...] = (
        {},
        {"ids": []},
        {"all": False},
        {"all": "true"},
        {"all": True, "ids": None},
        {"ids": [str(id)], "all": None},
        {"ids": [str(id)], "other": True},
    )
    for invalid in invalid_inputs:
        with pytest.raises(ValidationError):
            ReadInput.model_validate(invalid)
