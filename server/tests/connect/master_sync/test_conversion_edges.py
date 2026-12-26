from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from datafoundation.connect.master_sync.conversion import (
    _normalized_key,
    convert_property,
    identity_data,
    payload_data,
)
from datafoundation.connect.master_sync.mapping import (
    FieldMapping,
    MappingError,
    Property,
    Transform,
    validate_mapping,
)
from tests.connect.master_sync.test_master_sync import CTX, DS, OBJ, SPEC, VM

OPTIONS = [{"value": "a", "label": "A"}, {"value": "b", "label": "B"}]


@pytest.mark.parametrize(
    ("kind", "config", "source", "value", "expected"),
    [
        ("text", {}, "integer", 7, "7"),
        ("name", {}, "boolean", True, "true"),
        ("textarea", {}, "date", date(2026, 1, 1), "2026-01-01"),
        ("phone", {}, "string", "13812341234", "13812341234"),
        ("phone", {}, "string", "010-12345678", "010-12345678"),
        ("bank", {}, "string", "6222021234567890123", "6222021234567890123"),
        ("number", {"decimals": 2}, "number", Decimal("1.235"), 1.24),
        ("radio", {"options": OPTIONS}, "string", "B", "b"),
        ("select", {"options": OPTIONS, "multiple": True}, "array", ["B", "a", "B"], ["a", "b"]),
        ("gender", {}, "string", "女", "2"),
        ("ethnicity", {}, "integer", 56, "56"),
        (
            "cascader",
            {"options": [{"value": "p", "label": "P", "children": OPTIONS}]},
            "array",
            ["P", "B"],
            ["p", "b"],
        ),
        ("date", {"date_type": "year"}, "date", date(2026, 1, 1), "2026"),
        ("date", {"date_type": "month"}, "date", date(2026, 1, 1), "2026-01"),
        (
            "date",
            {"date_type": "date"},
            "timestamp",
            datetime(2026, 1, 1, tzinfo=UTC),
            "2026-01-01",
        ),
        (
            "date",
            {"date_type": "daterange"},
            None,
            [date(2026, 1, 1), date(2026, 2, 1)],
            ["2026-01-01", "2026-02-01"],
        ),
        (
            "address",
            {"scope": 2},
            "array",
            ["330000", "330100"],
            {"codes": ["330000", "330100"], "detail": ""},
        ),
        (
            "address",
            {"scope": 1},
            None,
            {"codes": "330000", "detail": "Street"},
            {"codes": ["330000"], "detail": "Street"},
        ),
        ("text", {}, "string", None, None),
    ],
)
def test_valid_conversion(
    kind: str, config: Mapping[str, object], source: str | None, value: object, expected: object
) -> None:
    assert convert_property(Property("x", kind, config), value, source, CTX) == expected


@pytest.mark.parametrize(
    ("kind", "config", "source", "value"),
    [
        ("text", {}, "array", {}),
        ("text", {"max_length": 1}, "string", "too long"),
        ("text", {}, "string", "x\x00y"),
        ("email", {}, "string", "invalid"),
        ("phone", {}, "string", "1234"),
        ("bank", {}, "string", "123"),
        ("identity", {}, "string", "bad"),
        ("identity", {}, "string", "11010519490231002X"),
        ("phone", {}, "number", 12345678.0),
        ("number", {}, "number", True),
        ("number", {}, "number", float("inf")),
        ("number", {}, "number", Decimal("1e15")),
        ("number", {}, "number", Decimal("1.1234567890123456")),
        ("number", {"decimals": 11}, "number", 1.1),
        ("number", {"decimals": "2"}, "number", 1.1),
        ("number", {}, "number", Decimal("1e-10000")),
        ("age", {}, "integer", -1),
        ("radio", {}, "string", "a"),
        ("radio", {"options": [None]}, "string", "a"),
        ("radio", {"options": OPTIONS}, "string", "not-found"),
        ("radio", {"options": OPTIONS}, "boolean", True),
        ("checkbox", {"options": OPTIONS}, "string", "a"),
        (
            "cascader",
            {"options": [{"value": "p", "label": "P", "children": OPTIONS}]},
            "array",
            ["P"],
        ),
        ("cascader", {"options": OPTIONS}, "string", "A"),
        ("date", {"date_type": "date"}, "string", "2026-01-01"),
        ("date", {"disable_future": True}, "date", date(2099, 1, 1)),
        ("date", {"disable_past": True}, "date", date(2000, 1, 1)),
        ("date", {"date_type": "daterange"}, None, [date(2026, 2, 1), date(2026, 1, 1)]),
        ("date", {"date_type": "daterange"}, None, [date(2026, 1, 1)]),
        ("date", {"date_type": "datetime"}, "date", date(2026, 1, 1)),
        ("address", {"scope": 2}, "array", ["330000", "x"]),
        ("address", {"scope": 1, "detail": False}, None, {"codes": "330000", "detail": "Street"}),
        ("address", {"scope": 1}, None, {"wrong": "330000"}),
        ("formula", {}, "number", 1),
        ("department", {}, "string", "Unknown"),
    ],
)
def test_invalid_conversion(
    kind: str, config: Mapping[str, object], source: str | None, value: object
) -> None:
    with pytest.raises(MappingError):
        convert_property(Property("x", kind, config), value, source, CTX)


@pytest.mark.parametrize(
    ("transform", "value", "expected"),
    [
        (Transform("trim"), " x ", "x"),
        (Transform("upper"), " x ", "X"),
        (Transform("lower"), " X ", "x"),
        (Transform("concat", {"columns": ["code", "name"], "separator": "-"}), "x", "C-x"),
        (Transform("value_map", {"map": {"X": "mapped"}}), "X", "mapped"),
        (Transform("value_map", {"map": {"Y": "mapped"}}), "X", "X"),
    ],
)
def test_text_transforms(transform: Transform, value: object, expected: object) -> None:
    m = validate_mapping(
        replace(SPEC, fields=(FieldMapping("name", "name", transform=transform),)), DS, OBJ
    )
    data, _ = payload_data(m, {"code": "C", "name": value}, {"code": "C"}, CTX)
    assert data["name"] == expected


def test_parse_date_timezone_and_bad_values() -> None:
    for transform, raw in (
        (Transform("parse_date", {"format": "%Y-%m-%d %H:%M"}), "2026-01-01 12:00"),
        (Transform("timezone", {"timezone": "Asia/Shanghai"}), datetime(2026, 1, 1, 12)),
    ):
        m = validate_mapping(
            replace(SPEC, fields=(FieldMapping("when", "when_at", transform=transform),)), DS, OBJ
        )
        data, _ = payload_data(m, {"when_at": raw}, {"code": "C"}, CTX)
        assert data["when"] == "2026-01-01T12:00:00+08:00"
    m = validate_mapping(
        replace(
            SPEC,
            fields=(
                FieldMapping(
                    "when", "when_at", transform=Transform("parse_date", {"format": "%Y-%m-%d"})
                ),
            ),
        ),
        DS,
        OBJ,
    )
    with pytest.raises(MappingError, match="date_invalid"):
        payload_data(m, {"when_at": "bad"}, {"code": "C"}, CTX)
    with pytest.raises(MappingError, match="source_column_missing"):
        payload_data(m, {}, {"code": "C"}, CTX)
    with pytest.raises(MappingError):
        convert_property(
            Property("x", "date", {"date_type": "datetime"}),
            datetime(2026, 11, 1, 1, 30),
            "timestamp",
            replace(CTX, source_timezone="America/New_York"),
        )
    with pytest.raises(MappingError):
        identity_data(VM, {}, CTX)
    assert _normalized_key("a" * 801).startswith("md5:")
    assert _normalized_key(["a", 1.5]) == "a|1.5"
    assert _normalized_key(True) == "true"
