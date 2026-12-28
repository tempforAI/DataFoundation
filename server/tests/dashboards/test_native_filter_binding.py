"""Execute the public dashboard's filter binding on synthetic in-memory orders."""

from dataclasses import replace
from datetime import date
from decimal import Decimal

import duckdb

from datafoundation.dashboards.simple_plan import check_dashboard, plan_dashboard
from datafoundation.semantic.simple_compile import CompiledSimple
from tests.dashboards.test_simple_plan import ACTOR, _semantic, _spec
from tests.semantic.test_simple_document import CATALOG, NOW


def _read(
    connection: duckdb.DuckDBPyConnection,
    compiled: CompiledSimple,
) -> list[tuple[object, ...]]:
    query = compiled.rewritten
    assert query.datasets == ("raw.orders",)
    cursor = connection.execute(query.sql, dict(query.parameters))
    description = cursor.description
    assert description is not None
    assert tuple(column[0] for column in description) == compiled.columns
    return cursor.fetchall()


def test_only_opted_in_card_uses_native_date_filter() -> None:
    catalog = {"raw.orders": replace(CATALOG["raw.orders"], physical=("memory", "main", "orders"))}
    semantic = _semantic()
    saved = check_dashboard(_spec(), semantic, catalog=catalog, actor=ACTOR, grants=(), now=NOW)
    kpi, pie = plan_dashboard(
        saved,
        semantic,
        catalog=catalog,
        actor=ACTOR,
        grants=(),
        now=NOW,
        filters={"time": {"from": "2026-03-01", "to": "2026-03-31"}},
    )
    assert (kpi.widget, pie.widget) == ("kpi", "pie")
    assert kpi.compiled is not None and pie.compiled is not None
    assert kpi.compiled.columns == ("sales",)
    assert pie.compiled.columns == ("orders__line", "total")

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
                (date(2026, 1, 1), Decimal("2.25"), "North"),
                (date(2026, 1, 20), Decimal("4.50"), "South"),
                (date(2026, 1, 31), Decimal("3.75"), "North"),
                (date(2026, 2, 1), Decimal("99.00"), "North"),
                (date(2026, 3, 1), Decimal("11.25"), "North"),
                (date(2026, 3, 31), Decimal("8.75"), "South"),
                (date(2026, 4, 1), Decimal("111.00"), "South"),
            ],
        )
        connection.execute("SET lock_configuration=true")
        settings = connection.execute(
            "SELECT current_setting('enable_external_access'), "
            "current_setting('autoinstall_known_extensions'), "
            "current_setting('autoload_known_extensions'), current_setting('lock_configuration')"
        ).fetchone()
        assert settings == (False, False, False, True)
        sales = _read(connection, kpi.compiled)
        grouped = _read(connection, pie.compiled)

    assert sales == [(Decimal("20.00"),)]
    assert isinstance(sales[0][0], Decimal)
    assert len(grouped) == 2 and all(isinstance(amount, Decimal) for _, amount in grouped)
    assert set(grouped) == {("North", Decimal("6.00")), ("South", Decimal("4.50"))}
