import hashlib
from datetime import date
from decimal import Decimal

from datafoundation.openapi.push_append_shape import (
    AppendColumn,
    AppendSchema,
    _compact_size,
    _decode_exact,
    check_append,
)


def test_exact_decimal_number_and_string_keep_compact_utf8_and_raw_digest() -> None:
    schema = AppendSchema(
        (AppendColumn("label", "string", False), AppendColumn("amount", "decimal(18,2)", False))
    )
    raw = (
        '{"rows":[{"label":"机组A","amount":9007199254740993.25},'
        '{"label":"机组B","amount":"9007199254740993.25"}]}'
    ).encode("utf-8")
    decoded = _decode_exact(raw)
    assert isinstance(decoded, dict)
    rows = decoded["rows"]
    assert isinstance(rows, list)
    assert [_compact_size(row) for row in rows] == [48, 50]

    batch = check_append(schema, raw)
    expected = Decimal("9007199254740993.25")
    assert batch.rows == (("机组A", expected), ("机组B", expected))
    for _, amount in batch.rows:
        assert isinstance(amount, Decimal) and amount.as_tuple().exponent == -2
    assert batch.byte_count == len(raw) == 110
    assert batch.body_sha256 == hashlib.sha256(raw).hexdigest()


def test_decimal_38_digits_exact_scale_and_ordinary_mixed_primitive_rows() -> None:
    schema = AppendSchema(
        (
            AppendColumn("label", "string", False, 12),
            AppendColumn("amount", "decimal(38,4)", True),
            AppendColumn("count", "integer", False),
            AppendColumn("completed", "boolean", False),
            AppendColumn("day", "date", True),
        )
    )
    raw = (
        '{"op":"append","rows":['
        '{"label":"机组A","amount":1234567890123456789012345678901234.567800,'
        '"count":9007199254740993,"completed":true,"day":"2026-12-25"},'
        '{"label":"line B","amount":"1234567890123456789012345678901234.5678",'
        '"count":0,"completed":false},'
        '{"label":"line C","amount":null,"count":-12,"completed":true,"day":"2026-12-26"},'
        '{"label":"line D","amount":-0.00,"count":1,"completed":false}]}'
    ).encode("utf-8")
    batch = check_append(schema, raw)
    expected = Decimal("1234567890123456789012345678901234.5678")
    assert batch.rows == (
        ("机组A", expected, 9007199254740993, True, date(2026, 12, 25)),
        ("line B", expected, 0, False, None),
        ("line C", None, -12, True, date(2026, 12, 26)),
        ("line D", Decimal("-0.0000"), 1, False, None),
    )
    for row in batch.rows[:2]:
        amount = row[1]
        assert isinstance(amount, Decimal)
        assert len(amount.as_tuple().digits) == 38 and amount.as_tuple().exponent == -4
    zero = batch.rows[3][1]
    assert isinstance(zero, Decimal) and zero.as_tuple() == Decimal("-0.0000").as_tuple()
    assert all(type(row[2]) is int and type(row[3]) is bool for row in batch.rows)
    assert batch.byte_count == len(raw) and batch.body_sha256 == hashlib.sha256(raw).hexdigest()
