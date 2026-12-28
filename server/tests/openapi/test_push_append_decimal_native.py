"""Normal exact append values round-trip through one owned in-memory DuckDB table."""

import hashlib
from datetime import date
from decimal import Decimal

import duckdb

from datafoundation.openapi.push_append_shape import AppendColumn, AppendSchema, check_append


def test_exact_append_decimals_round_trip_native_bound_values() -> None:
    assert duckdb.__version__ == "2.0.1"
    schema = AppendSchema(
        (
            AppendColumn("label", "string", False),
            AppendColumn("amount", "decimal(18,2)", False),
            AppendColumn("wide", "decimal(38,4)", True),
            AppendColumn("count", "integer", False),
            AppendColumn("completed", "boolean", False),
            AppendColumn("day", "date", False),
        )
    )
    raw = (
        '{"rows":[{"label":"机组A","amount":9007199254740993.25,'
        '"wide":1234567890123456789012345678901234.5678,'
        '"count":9007199254740993,"completed":true,"day":"2026-12-25"},'
        '{"label":"机组B","amount":"9007199254740993.25","wide":null,'
        '"count":-12,"completed":false,"day":"2026-12-26"}]}'
    ).encode()
    parsed = check_append(schema, raw)
    amount = Decimal("9007199254740993.25")
    wide = Decimal("1234567890123456789012345678901234.5678")
    expected = (
        ("机组A", amount, wide, 9007199254740993, True, date(2026, 12, 25)),
        ("机组B", amount, None, -12, False, date(2026, 12, 26)),
    )
    assert parsed.rows == expected
    assert parsed.byte_count == len(raw) == 279
    assert parsed.body_sha256 == hashlib.sha256(raw).hexdigest()

    with duckdb.connect(
        ":memory:",
        config={
            "threads": "1",
            "enable_external_access": "false",
            "autoinstall_known_extensions": "false",
            "autoload_known_extensions": "false",
        },
    ) as connection:
        connection.execute("SET lock_configuration=true")
        settings = connection.execute(
            "SELECT current_setting('threads'), current_setting('enable_external_access'), "
            "current_setting('autoinstall_known_extensions'), "
            "current_setting('autoload_known_extensions'), current_setting('lock_configuration')"
        ).fetchone()
        assert settings == (1, False, False, False, True)
        connection.execute(
            "CREATE TABLE append_rows(label VARCHAR, amount DECIMAL(18,2), "
            "wide DECIMAL(38,4), count BIGINT, completed BOOLEAN, day DATE)"
        )
        connection.executemany(
            "INSERT INTO append_rows VALUES (?, ?, ?, ?, ?, ?)", list(parsed.rows)
        )
        cursor = connection.execute(
            "SELECT label, amount, wide, count, completed, day FROM append_rows ORDER BY label"
        )
        description = cursor.description
        assert description is not None
        assert tuple(column[0] for column in description) == (
            "label",
            "amount",
            "wide",
            "count",
            "completed",
            "day",
        )
        assert tuple(str(column[1]) for column in description) == (
            "VARCHAR",
            "DECIMAL(18,2)",
            "DECIMAL(38,4)",
            "BIGINT",
            "BOOLEAN",
            "DATE",
        )
        actual = cursor.fetchall()

    assert actual == list(expected)
    for row in actual:
        assert type(row[1]) is Decimal and row[1].as_tuple() == amount.as_tuple()
        assert type(row[3]) is int and type(row[4]) is bool and type(row[5]) is date
    assert type(actual[0][2]) is Decimal and actual[0][2].as_tuple() == wide.as_tuple()
    assert actual[1][2] is None
