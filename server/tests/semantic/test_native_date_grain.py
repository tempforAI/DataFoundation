"""Normal checked DATE day/month plans use the original gateway and owned native rows."""

from dataclasses import fields, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from importlib.metadata import version
from typing import Literal

import duckdb
from sqlglot import exp, parse_one

from datafoundation.gateway.rewrite import CatalogEntry
from datafoundation.semantic.simple_compile import (
    CompiledSimple,
    SimpleEquality,
    SimpleQuery,
    compile_simple,
)
from datafoundation.semantic.simple_document import CheckedSimpleDocument, validate_simple_document
from tests.semantic.test_simple_document import CATALOG, NOW, PUBLISHER, _doc


def _context() -> tuple[CheckedSimpleDocument, dict[str, CatalogEntry]]:
    catalog = {"raw.orders": replace(CATALOG["raw.orders"], physical=("memory", "main", "orders"))}
    checked = validate_simple_document(
        _doc(),
        catalog=catalog,
        publisher=PUBLISHER,
        features=frozenset({"df.metric.manage"}),
        grants=(),
        now=NOW,
    )
    return checked, catalog


def _query(dimensions: tuple[str, ...] = ()) -> SimpleQuery:
    return SimpleQuery("sales", dimensions, date(2024, 1, 31), date(2024, 3, 2))


def _compile(query: SimpleQuery, grain: Literal["day", "month"]) -> CompiledSimple:
    checked, catalog = _context()
    return compile_simple(
        checked, query, catalog=catalog, actor=PUBLISHER, grants=(), now=NOW, grain=grain
    )


def _shape(compiled: CompiledSimple, query: SimpleQuery, grain: str) -> None:
    statement = parse_one(compiled.logical_sql, read="duckdb")
    selected = statement.expressions[0]
    assert isinstance(selected, exp.Alias) and selected.alias == "metric_time"
    bucket = selected.this
    assert isinstance(bucket, (exp.DateTrunc, exp.TimestampTrunc))
    assert isinstance(bucket.this, exp.Column) and bucket.this.name == "day"
    unit = bucket.args.get("unit")
    assert isinstance(unit, (exp.Literal, exp.Var)) and unit.name.upper() == grain.upper()
    group = statement.args.get("group")
    assert isinstance(group, exp.Group)
    assert len(group.expressions) == 1 + len(query.dimensions)
    assert group.expressions[0] == bucket
    order = statement.args.get("order")
    assert isinstance(order, exp.Order) and len(order.expressions) == 1
    ordered = order.expressions[0]
    assert isinstance(ordered, exp.Ordered) and ordered.this == bucket
    assert not ordered.args.get("desc") and ordered.args.get("nulls_first") is False
    where = statement.args.get("where")
    assert isinstance(where, exp.Where)
    bounds: dict[str, str] = {}
    for predicate in where.find_all(exp.GTE, exp.LT):
        assert isinstance(predicate.this, exp.Column) and predicate.this.name == "day"
        value = predicate.expression
        assert isinstance(value, exp.Cast) and value.to.this == exp.DataType.Type.DATE
        assert isinstance(value.this, exp.Literal) and value.this.is_string
        bounds["start" if isinstance(predicate, exp.GTE) else "end"] = str(value.this.this)
    assert bounds == {"start": query.start.isoformat(), "end": query.end.isoformat()}
    rewritten = parse_one(compiled.rewritten.sql, read="duckdb")
    limit = rewritten.args.get("limit")
    assert isinstance(limit, exp.Limit) and isinstance(limit.expression, exp.Literal)
    assert int(limit.expression.this) == query.max_rows + 1
    assert compiled.rewritten.max_rows == query.max_rows
    assert compiled.rewritten.datasets == ("raw.orders",)
    assert not any(compiled.rewritten.output_masks) and not compiled.rewritten.visible_relations


def _native(*compiled: CompiledSimple) -> list[list[tuple[object, ...]]]:
    assert duckdb.__version__ == "2.0.1" and version("sqlglot") == "30.40.0"
    with duckdb.connect(
        ":memory:",
        config={
            "threads": "1",
            "enable_external_access": "false",
            "autoinstall_known_extensions": "false",
            "autoload_known_extensions": "false",
        },
    ) as connection:
        connection.execute("CREATE TABLE orders(day DATE, amount DECIMAL(12,2), line VARCHAR)")
        connection.executemany(
            "INSERT INTO orders VALUES (?, ?, ?)",
            [
                (date(2024, 1, 30), Decimal("1000.00"), "North"),
                (date(2024, 1, 31), Decimal("10.25"), "North"),
                (date(2024, 1, 31), Decimal("2.75"), "South"),
                (date(2024, 2, 1), Decimal("7.00"), "North"),
                (date(2024, 2, 29), Decimal("5.00"), "North"),
                (date(2024, 3, 1), Decimal("3.00"), "South"),
                (date(2024, 3, 2), Decimal("1000.00"), "North"),
            ],
        )
        connection.execute("SET lock_configuration=true")
        settings = connection.execute(
            "SELECT current_setting('threads'), current_setting('enable_external_access'), "
            "current_setting('autoinstall_known_extensions'), "
            "current_setting('autoload_known_extensions'), current_setting('lock_configuration')"
        ).fetchone()
        assert settings == (1, False, False, False, True)
        results: list[list[tuple[object, ...]]] = []
        for plan in compiled:
            cursor = connection.execute(plan.rewritten.sql, dict(plan.rewritten.parameters))
            description = cursor.description
            assert description is not None
            assert tuple(column[0] for column in description) == plan.columns
            expected_types = (
                ("TIMESTAMP", "DECIMAL(38,2)")
                if len(plan.columns) == 2
                else ("TIMESTAMP", "VARCHAR", "DECIMAL(38,2)")
            )
            assert tuple(str(column[1]) for column in description) == expected_types
            rows = cursor.fetchall()
            for row in rows:
                bucket_value = row[0]
                assert type(bucket_value) is datetime and bucket_value.tzinfo is None
                assert (
                    bucket_value.hour,
                    bucket_value.minute,
                    bucket_value.second,
                    bucket_value.microsecond,
                ) == (0, 0, 0, 0)
                assert isinstance(row[-1], Decimal)
            results.append(rows)
    return results


def test_day_grain_compiles_checked_date_and_native_chronological_buckets() -> None:
    query = _query()
    plan = _compile(query, "day")
    assert plan.columns == ("metric_time", "sales")
    _shape(plan, query, "day")
    assert _native(plan) == [
        [
            (datetime(2024, 1, 31), Decimal("13.00")),
            (datetime(2024, 2, 1), Decimal("7.00")),
            (datetime(2024, 2, 29), Decimal("5.00")),
            (datetime(2024, 3, 1), Decimal("3.00")),
        ]
    ]
    checked, catalog = _context()
    plain = compile_simple(checked, query, catalog=catalog, actor=PUBLISHER, grants=(), now=NOW)
    assert plain == compile_simple(
        checked, query, catalog=catalog, actor=PUBLISHER, grants=(), now=NOW, grain=None
    )
    assert tuple(item.name for item in fields(SimpleQuery)) == (
        "metric",
        "dimensions",
        "start",
        "end",
        "max_rows",
        "order",
        "where",
    )
    assert tuple(item.name for item in fields(CompiledSimple)) == (
        "logical_sql",
        "rewritten",
        "columns",
    )
    start = date(2024, 1, 1)
    bounded = replace(query, start=start, end=start + timedelta(days=1000))
    _shape(_compile(bounded, "day"), bounded, "day")


def test_month_grain_keeps_partial_calendar_months_and_categorical_groups() -> None:
    query = _query()
    plan = _compile(query, "month")
    grouped_query = _query(("orders.line",))
    grouped = _compile(grouped_query, "month")
    filtered_query = replace(query, where=(SimpleEquality("orders.line", "North"),))
    filtered = _compile(filtered_query, "month")
    assert plan.columns == filtered.columns == ("metric_time", "sales")
    assert grouped.columns == ("metric_time", "orders__line", "sales")
    for item, original in ((plan, query), (grouped, grouped_query), (filtered, filtered_query)):
        _shape(item, original, "month")
    scalar_rows, grouped_rows, filtered_rows = _native(plan, grouped, filtered)
    assert scalar_rows == [
        (datetime(2024, 1, 1), Decimal("13.00")),
        (datetime(2024, 2, 1), Decimal("12.00")),
        (datetime(2024, 3, 1), Decimal("3.00")),
    ]
    assert [row[0] for row in grouped_rows] == [
        datetime(2024, 1, 1),
        datetime(2024, 1, 1),
        datetime(2024, 2, 1),
        datetime(2024, 3, 1),
    ]
    assert set(grouped_rows) == {
        (datetime(2024, 1, 1), "North", Decimal("10.25")),
        (datetime(2024, 1, 1), "South", Decimal("2.75")),
        (datetime(2024, 2, 1), "North", Decimal("12.00")),
        (datetime(2024, 3, 1), "South", Decimal("3.00")),
    }
    assert filtered_rows == [
        (datetime(2024, 1, 1), Decimal("10.25")),
        (datetime(2024, 2, 1), Decimal("12.00")),
    ]
