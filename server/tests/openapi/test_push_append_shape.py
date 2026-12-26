import hashlib
import json
from datetime import date

import pytest

from datafoundation.openapi.push_append_shape import (
    AppendColumn,
    AppendSchema,
    PushShapeInvalid,
    check_append,
)

SCHEMA = AppendSchema(
    (
        AppendColumn("label", "string", False, 12),
        AppendColumn("count", "integer", False),
        AppendColumn("completed", "boolean", False),
        AppendColumn("day", "date", True),
    )
)


def _body(rows: list[dict[str, object]]) -> bytes:
    return json.dumps({"rows": rows}, separators=(",", ":")).encode()


def test_valid_primitive_rows_and_original_body_digest() -> None:
    raw = _body(
        [
            {"label": "line a", "count": 12, "completed": True, "day": "2026-12-25"},
            {"label": "line b", "count": 0, "completed": False},
        ]
    )
    batch = check_append(SCHEMA, raw)
    assert batch.rows == (("line a", 12, True, date(2026, 12, 25)), ("line b", 0, False, None))
    assert batch.body_sha256 == hashlib.sha256(raw).hexdigest() and batch.byte_count == len(raw)


def test_atomic_invalid_batch_and_bounded_problems() -> None:
    good = {"label": "line a", "count": 1, "completed": True}
    bad = {"label": "name exceeding limit", "count": True, "completed": 1}
    with pytest.raises(PushShapeInvalid) as error:
        check_append(SCHEMA, _body([good, bad]))
    assert error.value.code == "push_rows_invalid"
    assert [(p.row, p.field, p.code) for p in error.value.problems] == [
        (1, "label", "too_long"),
        (1, "count", "type_mismatch"),
        (1, "completed", "type_mismatch"),
    ]
    with pytest.raises(PushShapeInvalid) as error:
        check_append(SCHEMA, _body([{}] * 40))
    assert len(error.value.problems) == 100 and error.value.truncated


def test_unsupported_or_missing_fields_no_partial_rows() -> None:
    with pytest.raises(PushShapeInvalid) as error:
        check_append(SCHEMA, _body([{"label": "a", "count": 1}]))
    assert error.value.problems[0].code == "required"
    with pytest.raises(PushShapeInvalid) as error:
        check_append(SCHEMA, _body([{"label": "ok", "count": 1, "completed": False, "extra": 1}]))
    assert error.value.problems[0].code == "unknown_field"
    with pytest.raises(PushShapeInvalid, match="bad_request"):
        check_append(SCHEMA, b'{"op":"upsert","rows":[{}]}')
