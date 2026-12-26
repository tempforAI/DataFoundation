from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from datafoundation.connect.http import shape


@pytest.mark.req("06:C-25")
def test_flatten_nested_names_collisions_and_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    records = (
        {
            "camelCase": 1,
            "camel_case": 2,
            "中文": "label",
            "0number": 3,
            "object": {"a": {"b": {"c": 1}}},
            "array": [1, 2],
            "flag": True,
            "mixed": 1,
        },
        {"mixed": 1.2, "nullable": None, "very_big": 2**80, "flag": "not-bool"},
    )
    projected = shape.project(records)
    columns = {c.name: c.kind for c in projected.columns}
    assert columns["camel_case"] == "integer" and columns["camel_case_2"] == "integer"
    assert columns["f_0number"] == "integer"
    assert columns["object__a__b"] == "json" and projected.rows[0]["object__a__b"] == '{"c":1}'
    assert columns["array"] == "json"
    assert columns["mixed"] == "float" and columns["flag"] == "string"
    assert projected.rows[1]["nullable"] is None
    assert shape.normalize("") == "f_empty"
    monkeypatch.setattr(shape, "MAX_COLUMNS", 1)
    bounded = shape.project(records)
    assert bounded.columns_truncated and len(bounded.columns) == 1


@pytest.mark.req("06:C-25")
def test_declared_casts_and_failures() -> None:
    fields = [
        {"name": kind, "path": "$." + kind, "type": kind}
        for kind in (
            "integer",
            "decimal",
            "float",
            "boolean",
            "date",
            "timestamp",
            "timestamptz",
            "json",
            "string",
        )
    ]
    values = {
        "integer": "12",
        "decimal": "12345678901234567890.12",
        "float": "1e2",
        "boolean": "TRUE",
        "date": "2026-12-24",
        "timestamp": "2026-12-24T12:00:00",
        "timestamptz": "2026-12-24T12:00:00+00:00",
        "json": {"a": 1},
        "string": [1],
    }
    bad = {
        "integer": True,
        "decimal": "nan",
        "float": "inf",
        "boolean": "x",
        "date": "bad",
        "timestamp": "2026-12-24T12:00:00+00:00",
        "timestamptz": "2026-12-24T12:00:00",
    }
    result = shape.project((values, bad), fields)
    row = result.rows[0]
    assert row["integer"] == 12 and row["decimal"] == Decimal(str(values["decimal"]))
    assert row["float"] == 100.0 and row["boolean"] is True
    assert row["date"] == date(2026, 12, 24) and isinstance(row["timestamp"], datetime)
    assert row["timestamptz"].tzinfo is not None
    assert row["json"] == '{"a":1}' and row["string"] == "[1]"
    assert len(result.cast_failures) == 7
    assert shape._cast(True, "boolean") is True
    assert shape._cast("24/12/2026", "date", format="%d/%m/%Y") == date(2026, 12, 24)
    for value, kind in (
        (True, "decimal"),
        (True, "float"),
        (str(2**80), "integer"),
        ("x", "invalid"),
    ):
        with pytest.raises(ValueError):
            shape._cast(value, kind)
