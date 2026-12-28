import hashlib
from datetime import date
from decimal import Decimal

from datafoundation.openapi.push_append_projection import project_append_candidate
from datafoundation.openapi.push_append_shape import AppendColumn, AppendSchema, check_append


def test_exact_decimal_projection_adds_nullable_date_and_text_without_recounting_body() -> None:
    old = AppendSchema(
        (
            AppendColumn("label", "string", False, 12),
            AppendColumn("amount", "decimal(18,2)", False),
        )
    )
    new = AppendSchema(
        (
            *old.columns,
            AppendColumn("day", "date", True),
            AppendColumn("note", "string", True, 24),
        )
    )
    raw = (
        '{"rows":[{"label":"机组A","amount":9007199254740993.25},'
        '{"label":"机组B","amount":"9007199254740993.25"}]}'
    ).encode()
    before = check_append(old, raw)
    projected = project_append_candidate(old, new, raw)
    amount = Decimal("9007199254740993.25")
    assert projected.source_schema == old and projected.target_schema == new
    assert projected.projected_rows == (
        ("机组A", amount, None, None),
        ("机组B", amount, None, None),
    )
    assert tuple(row[:2] for row in projected.projected_rows) == before.rows
    for row in projected.projected_rows:
        cell = row[1]
        assert isinstance(cell, Decimal) and cell.as_tuple() == amount.as_tuple()
    assert projected.source_byte_count == before.byte_count == len(raw)
    assert projected.source_body_sha256 == before.body_sha256 == hashlib.sha256(raw).hexdigest()
    assert check_append(old, raw) == before

    new_raw = (
        '{"rows":[{"label":"机组C","amount":"20.10",'
        '"day":"2026-12-26","note":"巡检"}]}'
    ).encode()
    new_checked = check_append(new, new_raw)
    assert new_checked.rows == (("机组C", Decimal("20.10"), date(2026, 12, 26), "巡检"),)
    new_amount = new_checked.rows[0][1]
    assert isinstance(new_amount, Decimal) and new_amount.as_tuple().exponent == -2
    assert new_checked.byte_count == len(new_raw)
    assert new_checked.body_sha256 == hashlib.sha256(new_raw).hexdigest()


def test_primitive_projection_preserves_original_field_order_values_and_digest() -> None:
    old = AppendSchema(
        (
            AppendColumn("label", "string", False, 12),
            AppendColumn("count", "integer", False),
            AppendColumn("completed", "boolean", False),
            AppendColumn("day", "date", True),
        )
    )
    new = AppendSchema((*old.columns, AppendColumn("note", "string", True, 24)))
    raw = (
        b'{"rows":[{"label":"line a","count":12,"completed":true,"day":"2026-12-25"},'
        b'{"label":"line b","count":0,"completed":false}]}'
    )
    before = check_append(old, raw)
    projected = project_append_candidate(old, new, raw)
    assert projected.source_schema == old and projected.target_schema == new
    assert projected.projected_rows == (
        ("line a", 12, True, date(2026, 12, 25), None),
        ("line b", 0, False, None, None),
    )
    assert tuple(row[:4] for row in projected.projected_rows) == before.rows
    assert all(type(row[1]) is int and type(row[2]) is bool for row in projected.projected_rows)
    assert projected.source_body_sha256 == before.body_sha256 == hashlib.sha256(raw).hexdigest()
    assert projected.source_byte_count == before.byte_count == len(raw)
    assert check_append(old, raw) == before
