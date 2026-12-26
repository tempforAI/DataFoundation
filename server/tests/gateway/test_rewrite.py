"""Production gateway real DuckDB+policy regression, synthetic in-memory only."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from uuid import UUID

import duckdb
import pytest

from datafoundation.gateway.rewrite import CatalogEntry, GatewayError, rewrite
from datafoundation.policy.decision import ColumnSpec, DatasetSpec, Grant, PolicyPrincipal

TENANT = UUID(int=1)
USER = UUID(int=2)
NOW = datetime(2026, 12, 24, tzinfo=UTC)
P = PolicyPrincipal(TENANT, "member", "web", USER, attrs={"region": "east"})
ORDER_COLS = (
    ColumnSpec(UUID(int=10), "id", "order_id", "INTEGER", "public"),
    ColumnSpec(UUID(int=11), "region", "region", "VARCHAR", "internal"),
    ColumnSpec(UUID(int=12), "phone", "phone", "VARCHAR", "masked", "mask_phone"),
    ColumnSpec(UUID(int=13), "secret", "id_card", "VARCHAR", "secret"),
    ColumnSpec(UUID(int=14), "amount", "amount", "INTEGER", "internal"),
)
CUSTOMER_COLS = (
    ColumnSpec(UUID(int=20), "id", "customer_id", "INTEGER", "public"),
    ColumnSpec(UUID(int=21), "phone", "phone", "VARCHAR", "public"),
    ColumnSpec(UUID(int=22), "region", "region", "VARCHAR", "internal"),
)
DS = DatasetSpec(TENANT, UUID(int=100), "sales", "orders", "lake", ORDER_COLS)
CUSTOMERS = DatasetSpec(TENANT, UUID(int=101), "sales", "customers", "lake", CUSTOMER_COLS)
CATALOG = {
    "sales.orders": CatalogEntry(DS, ("memory", "main", "orders_physical")),
    "sales.customers": CatalogEntry(CUSTOMERS, ("memory", "main", "customers_physical")),
}
GRANTS = (
    Grant(
        TENANT,
        UUID(int=200),
        "member",
        str(USER),
        "dataset",
        str(DS.id),
        frozenset({"query"}),
        row_filter={"col": str(ORDER_COLS[1].id), "op": "eq", "value": "east"},
    ),
    Grant(
        TENANT,
        UUID(int=201),
        "member",
        str(USER),
        "dataset",
        str(CUSTOMERS.id),
        frozenset({"query"}),
        row_filter={"col": str(CUSTOMER_COLS[2].id), "op": "eq", "value": "east"},
    ),
)


@pytest.fixture
def con() -> Iterator[duckdb.DuckDBPyConnection]:
    conn = duckdb.connect(
        config={
            "autoload_known_extensions": "false",
            "autoinstall_known_extensions": "false",
            "enable_external_access": "false",
        }
    )
    conn.execute("""CREATE TABLE orders_physical(order_id INTEGER,region VARCHAR,phone VARCHAR,
        id_card VARCHAR,amount INTEGER);
        INSERT INTO orders_physical VALUES (1,'east','13800001111','hidden-a',10),
        (2,'east','13899991111','hidden-b',20),(3,'west','13900001111','hidden-c',999),
        (4,'east',NULL,'hidden-d',30);
        CREATE TABLE customers_physical(customer_id INTEGER,phone VARCHAR,region VARCHAR);
        INSERT INTO customers_physical VALUES (1,'13800001111','east'),(3,'13900001111','west');
        CREATE TABLE tenant_b(id INTEGER); INSERT INTO tenant_b VALUES(999);
    """)
    try:
        yield conn
    finally:
        conn.close()


def execute(con: duckdb.DuckDBPyConnection, sql: str) -> list[tuple[object, ...]]:
    plan = rewrite(sql, CATALOG, P, GRANTS, NOW)
    assert "hidden-a" not in plan.sql and "east" not in plan.sql
    return con.execute(plan.sql, dict(plan.parameters)).fetchall()


@pytest.mark.security
@pytest.mark.req("07:E-01")
def test_actual_mask_and_row_filter_before_every_outer_operation(
    con: duckdb.DuckDBPyConnection,
) -> None:
    plan = rewrite("SELECT * FROM sales.orders ORDER BY id", CATALOG, P, GRANTS, NOW)
    assert (
        "id_card" not in plan.sql
        and "east" not in plan.sql
        and list(plan.parameters.values()) == ["east"]
    )
    assert con.execute(plan.sql, dict(plan.parameters)).fetchall() == [
        (1, "east", "138****1111", 10),
        (2, "east", "138****1111", 20),
        (4, "east", None, 30),
    ]
    assert execute(con, "SELECT count(*),sum(amount),max(amount) FROM sales.orders") == [
        (3, 60, 30)
    ]
    assert execute(con, "SELECT id FROM sales.orders WHERE phone='13800001111'") == []
    assert execute(con, "SELECT count(*) FROM sales.orders GROUP BY phone ORDER BY 1") == [
        (1,),
        (2,),
    ]
    assert execute(
        con,
        "SELECT o.id,c.id FROM sales.orders o LEFT JOIN sales.customers c "
        "ON o.phone=c.phone ORDER BY o.id",
    ) == [(1, None), (2, None), (4, None)]
    assert execute(con, "WITH x AS (SELECT id FROM sales.orders) SELECT id FROM x ORDER BY id") == [
        (1,),
        (2,),
        (4,),
    ]
    assert execute(
        con, "SELECT id FROM sales.orders UNION SELECT id FROM sales.customers ORDER BY id"
    ) == [(1,), (2,), (4,)]


@pytest.mark.security
@pytest.mark.req("07:E-02")
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT secret FROM sales.orders",
        "SELECT id FROM sales.orders WHERE secret='x'",
        "SELECT id FROM sales.orders ORDER BY secret",
        "SELECT count(*) FROM sales.orders GROUP BY secret",
        "SELECT count(*) FROM sales.orders HAVING max(secret)='x'",
        "SELECT o.id FROM sales.orders o JOIN sales.customers c ON o.secret=c.phone",
        "WITH x AS (SELECT * FROM sales.orders) SELECT secret FROM x",
        "SELECT id FROM sales.orders WHERE EXISTS(SELECT secret FROM sales.orders)",
    ],
)
def test_hidden_column_match_is_same_as_missing(sql: str) -> None:
    with pytest.raises(GatewayError, match="column_not_found"):
        rewrite(sql, CATALOG, P, GRANTS, NOW)


@pytest.mark.security
@pytest.mark.req("07:E-32")
@pytest.mark.parametrize(
    ("sql", "code"),
    [
        ("ATTACH 'x' AS q", "statement_not_allowed"),
        ("PRAGMA version", "statement_not_allowed"),
        ("INSTALL httpfs", "statement_not_allowed"),
        ("LOAD httpfs", "statement_not_allowed"),
        ("COPY sales.orders TO 'x'", "statement_not_allowed"),
        ("UPDATE sales.orders SET amount=0", "statement_not_allowed"),
        ("SELECT 1; SELECT 2", "multiple_statements"),
        ("SELECT 1; ATTACH 'x' AS q", "multiple_statements"),
        ("SELECT * FROM read_csv('/etc/hosts')", "function_not_allowed"),
        ("SELECT * FROM read_parquet('s3://x/file')", "function_not_allowed"),
        ("SELECT * FROM postgres_query('x','SELECT 1')", "function_not_allowed"),
        ("SELECT * FROM duckdb_tables()", "function_not_allowed"),
        ("SELECT current_setting('enable_external_access')", "function_not_allowed"),
        ("SELECT * FROM '/etc/passwd'", "dataset_not_found"),
        ("SELECT * FROM orders_physical", "dataset_not_found"),
        ("SELECT * FROM memory.main.orders_physical", "dataset_not_found"),
        ("SELECT * FROM tenant_b", "dataset_not_found"),
        ("SELECT * FROM information_schema.tables", "dataset_not_found"),
        ("SELECT * FROM sales.orders TABLESAMPLE 50%", "syntax_not_allowed"),
        ("WITH RECURSIVE x AS (SELECT 1) SELECT * FROM x", "syntax_not_allowed"),
        ("SELECT ?", "syntax_not_allowed"),
        ("SELECT $df_p_0", "syntax_not_allowed"),
        ("SELECT 1 AS __vis_0", "reserved_name"),
        ("SELECT 1 AS __df_result_0", "reserved_name"),
        ("SELECT * FROM sales.orders LIMIT (SELECT 1)", "syntax_not_allowed"),
        ("SELECT * EXCLUDE(phone) FROM sales.orders", "syntax_not_allowed"),
    ],
)
def test_exact_gateway_escape_denials(sql: str, code: str) -> None:
    with pytest.raises(GatewayError) as info:
        rewrite(sql, CATALOG, P, GRANTS, NOW)
    assert info.value.code == code


@pytest.mark.security
@pytest.mark.req("07:E-13")
def test_bound_policy_injection_and_cte_name_collision(con: duckdb.DuckDBPyConnection) -> None:
    attack = "east' OR 1=1 --"
    grant = Grant(
        TENANT,
        UUID(int=300),
        "member",
        str(USER),
        "dataset",
        str(DS.id),
        frozenset({"query"}),
        row_filter={"col": str(ORDER_COLS[1].id), "op": "eq", "value": attack},
    )
    plan = rewrite("SELECT * FROM sales.orders", CATALOG, P, (grant,), NOW)
    assert attack not in plan.sql and attack in plan.parameters.values()
    assert con.execute(plan.sql, dict(plan.parameters)).fetchall() == []
    assert execute(
        con,
        "WITH orders_physical AS (SELECT id FROM sales.orders) "
        "SELECT id FROM orders_physical ORDER BY id",
    ) == [(1,), (2,), (4,)]
    assert execute(
        con, "WITH orders AS (SELECT 99 AS id) SELECT id FROM sales.orders ORDER BY id"
    ) == [(1,), (2,), (4,)]


@pytest.mark.security
@pytest.mark.req("07:E-01")
def test_required_filter_is_same_scope_literal_top_level_and(
    con: duckdb.DuckDBPyConnection,
) -> None:
    restricted = {"sales.orders": CatalogEntry(DS, ("memory", "main", "orders_physical"), ("id",))}
    for sql in (
        "SELECT id FROM sales.orders",
        "SELECT id FROM sales.orders WHERE id=1 OR amount=20",
        "SELECT id FROM sales.orders WHERE id=amount",
        "SELECT id FROM sales.orders WHERE id IS NOT NULL",
    ):
        with pytest.raises(GatewayError, match="required_filter_missing"):
            rewrite(sql, restricted, P, GRANTS, NOW)
    plan = rewrite(
        "SELECT id FROM sales.orders WHERE id BETWEEN 1 AND 2 AND amount>0",
        restricted,
        P,
        GRANTS,
        NOW,
        max_rows=1,
    )
    assert plan.sql.endswith("LIMIT 2")
    assert con.execute(plan.sql, dict(plan.parameters)).fetchall() == [(1,), (2,)]


@pytest.mark.security
@pytest.mark.req("07:E-01")
def test_constant_series_bounded_native_execution(con: duckdb.DuckDBPyConnection) -> None:
    assert execute(con, "SELECT n FROM range(1,4) AS x(n) ORDER BY n") == [(1,), (2,), (3,)]
    assert execute(con, "SELECT n FROM generate_series(4,2,-1) AS x(n) ORDER BY n") == [
        (2,),
        (3,),
        (4,),
    ]
    assert execute(
        con,
        "SELECT count(*) FROM generate_series(DATE '2026-01-01', "
        "DATE '2026-02-01', INTERVAL 1 DAY)",
    ) == [(32,)]
    assert execute(
        con,
        "SELECT count(*) FROM generate_series(DATE '2026-01-01', "
        "DATE '2026-04-01', INTERVAL 1 MONTH)",
    ) == [(4,)]
    assert execute(con, "SELECT count(*) FROM range(100000)") == [(100000,)]


@pytest.mark.security
@pytest.mark.req("07:E-32")
@pytest.mark.parametrize(
    ("sql", "code"),
    [
        ("SELECT range(1,10)", "function_not_allowed"),
        ("SELECT * FROM range(100001)", "too_complex"),
        ("SELECT * FROM generate_series(1,2,0)", "function_not_allowed"),
        ("SELECT * FROM generate_series(1,2,-1)", "function_not_allowed"),
        ("SELECT * FROM range(current_timestamp)", "function_not_allowed"),
        (
            "SELECT * FROM generate_series(DATE '2026-01-01',DATE '2027-01-01',INTERVAL 0 DAY)",
            "function_not_allowed",
        ),
        (
            "SELECT * FROM generate_series(DATE '2026-01-01',DATE '2027-01-01',INTERVAL 1 SECOND)",
            "function_not_allowed",
        ),
    ],
)
def test_series_nonconstant_direction_bounds(sql: str, code: str) -> None:
    with pytest.raises(GatewayError) as info:
        rewrite(sql, CATALOG, P, GRANTS, NOW)
    assert info.value.code == code


@pytest.mark.security
@pytest.mark.req("07:E-01")
def test_channel_row_bounds_and_deny_foreign_catalog() -> None:
    from dataclasses import replace

    agent = replace(P, channel="agent")
    with pytest.raises(GatewayError, match="policy_error"):
        rewrite("SELECT 1", {}, agent, (), NOW, max_rows=201)
    assert rewrite("SELECT 1", {}, agent, (), NOW).sql.endswith("LIMIT 201")
    assert rewrite("SELECT 1", {}, P, (), NOW, purpose="export").sql.endswith("LIMIT 1000001")
    with pytest.raises(GatewayError, match="policy_error"):
        rewrite("SELECT 1", {}, replace(P, channel="unknown"), (), NOW)
    other = replace(DS, tenant_id=UUID(int=99))
    with pytest.raises(GatewayError, match="dataset_not_found"):
        rewrite(
            "SELECT id FROM sales.orders",
            {"sales.orders": CatalogEntry(other, ("memory", "main", "orders_physical"))},
            P,
            GRANTS,
            NOW,
        )


@pytest.mark.security
@pytest.mark.req("07:E-01")
@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT id FROM SALES.ORDERS ORDER BY id", [(1,), (2,), (4,)]),
        ('SELECT "ID" FROM "Sales"."Orders" ORDER BY id', [(1,), (2,), (4,)]),
        ("SELECT sales.orders.id FROM sales.orders ORDER BY id", [(1,), (2,), (4,)]),
        (
            "SELECT a.id,b.id FROM sales.orders a JOIN sales.orders b "
            "ON a.phone=b.phone WHERE a.id<b.id",
            [(1, 2)],
        ),
        (
            "SELECT id FROM sales.orders WHERE EXISTS "
            "(SELECT 1 FROM sales.customers c WHERE c.id=orders.id)",
            [(1,)],
        ),
        ("SELECT (SELECT max(amount) FROM sales.orders)", [(30,)]),
        ("SELECT * FROM (SELECT sum(amount) AS total FROM sales.orders) x", [(60,)]),
        ("SELECT id FROM sales.orders INTERSECT SELECT id FROM sales.customers", [(1,)]),
        (
            "SELECT id FROM sales.orders EXCEPT SELECT id FROM sales.customers ORDER BY id",
            [(2,), (4,)],
        ),
        ("SELECT id FROM sales.orders ORDER BY id LIMIT 1", [(1,)]),
        ("SELECT id FROM sales.orders ORDER BY id OFFSET 1 LIMIT 1", [(2,)]),
        (
            "SELECT count(*) FROM sales.orders WHERE CAST('2026-01-01' AS TIMESTAMP) IS NOT NULL",
            [(3,)],
        ),
        ("SELECT count(*) FILTER (WHERE amount>10) FROM sales.orders", [(2,)]),
        ("SELECT id FROM sales.orders QUALIFY row_number() OVER (ORDER BY id)=1", [(1,)]),
        ("SELECT count(*) FROM sales.orders WHERE region IS NOT DISTINCT FROM 'east'", [(3,)]),
        ("SELECT count(*) FROM sales.orders WHERE id IN (1,2,3,4,5)", [(3,)]),
        ("SELECT id FROM sales.orders ORDER BY ALL", [(1,), (2,), (4,)]),
    ],
)
def test_v1_style_real_duckdb_constructs(
    con: duckdb.DuckDBPyConnection, sql: str, expected: list[tuple[object, ...]]
) -> None:
    # User-supplied literals may be regenerated; only policy raw values require parameters.
    plan = rewrite(sql, CATALOG, P, GRANTS, NOW)
    assert con.execute(plan.sql, dict(plan.parameters)).fetchall() == expected


@pytest.mark.security
@pytest.mark.req("07:E-32")
@pytest.mark.parametrize(
    ("sql", "code"),
    [
        ("", "syntax_error"),
        ("SELECT 1\x00", "syntax_error"),
        ("SELECT 'unclosed", "syntax_error"),
        ("SELECT FROM", "syntax_error"),
        ("SELECT " + " " * 100001, "input_too_large"),
        ("SELECT " + "(" * 33 + "1" + ")" * 33, "too_complex"),
        ("SELECT " + "NOT " * 5000 + "TRUE", "too_complex"),
        ("SELECT id FROM sales.orders WHERE " + " AND ".join(["id>0"] * 2000), "too_complex"),  # noqa: S608
        ("SELECT CAST('x' AS INET)", "syntax_not_allowed"),
        ("SELECT id FROM sales.orders LIMIT " + "9" * 100, "syntax_not_allowed"),
        ("SELECT id FROM sales.orders AT (VERSION => 1)", "syntax_not_allowed"),
        (
            "WITH x AS (SELECT id FROM y), y AS (SELECT id FROM sales.orders) SELECT * FROM x",
            "dataset_not_found",
        ),
        ("SELECT id FROM sаles.orders", "dataset_not_found"),
        ("SELECT idd FROM sales.orders", "column_not_found"),
    ],
)
def test_parser_bounds_and_fail_closed_name_resolution(sql: str, code: str) -> None:
    with pytest.raises(GatewayError) as exc:
        rewrite(sql, CATALOG, P, GRANTS, NOW)
    assert exc.value.code == code


@pytest.mark.security
@pytest.mark.req("07:E-01")
def test_policy_denial_reasons_and_bad_mapping() -> None:
    from dataclasses import replace

    discover = replace(GRANTS[0], actions=frozenset({"discover"}))
    with pytest.raises(GatewayError, match="dataset_query_forbidden"):
        rewrite("SELECT id FROM sales.orders", CATALOG, P, (discover,), NOW)
    with pytest.raises(GatewayError, match="dataset_export_forbidden"):
        rewrite("SELECT id FROM sales.orders", CATALOG, P, GRANTS, NOW, purpose="export")
    hidden = replace(GRANTS[0], column_rules={str(c.id): "hidden" for c in DS.columns})
    with pytest.raises(GatewayError, match="dataset_not_found"):
        rewrite("SELECT id FROM sales.orders", CATALOG, P, (hidden, discover), NOW)
    cases = [
        {"sales.orders": CatalogEntry(DS, ("memory", "pg_catalog", "secret"))},
        {"sales.orders": CatalogEntry(DS, ("private", "main", "secret"))},
        {"sales.orders": CatalogEntry(DS, ("memory", "main", ""))},
        {"sales.orders": CatalogEntry(replace(DS, name="other"), ("memory", "main", "secret"))},
        {
            "sales.orders": CatalogEntry(
                replace(DS, columns=ORDER_COLS + (ORDER_COLS[0],)), ("memory", "main", "secret")
            )
        },
    ]
    for catalog in cases:
        with pytest.raises(GatewayError, match="policy_error"):
            rewrite("SELECT id FROM sales.orders", catalog, P, GRANTS, NOW)
    api = replace(DS, kind="api")
    with pytest.raises(GatewayError, match="api_dataset_not_queryable"):
        rewrite(
            "SELECT id FROM sales.orders",
            {"sales.orders": CatalogEntry(api, ("memory", "main", "orders_physical"))},
            P,
            GRANTS,
            NOW,
        )


@pytest.mark.security
@pytest.mark.req("07:E-01")
def test_visible_relation_plan_unique_names_and_actual_filtered_execution(
    con: duckdb.DuckDBPyConnection,
) -> None:
    from dataclasses import replace

    from datafoundation.policy.decision import VisibleSet

    entry = replace(DS, object_key="orders")
    grant = replace(
        GRANTS[0],
        row_filter={
            "inherit_object": {
                "object": "orders",
                "match": "record_id",
                "columns": [str(ORDER_COLS[1].id)],
            }
        },
    )
    catalog = {"sales.orders": CatalogEntry(entry, ("memory", "main", "orders_physical"))}
    sets = {("orders", "record_id"): VisibleSet(False, (("east",),))}
    plan = rewrite(
        "SELECT a.id,b.id FROM sales.orders a JOIN sales.orders b ON a.id=b.id ORDER BY a.id",
        catalog,
        P,
        (grant,),
        NOW,
        visible_sets=sets,
    )
    assert [r.name for r in plan.visible_relations] == ["__vis_0", "__vis_1"]
    for relation in plan.visible_relations:
        assert relation.name in ("__vis_0", "__vis_1")
        con.execute(f'CREATE TEMP TABLE "{relation.name}"(k1 VARCHAR)')  # noqa: S608
        con.executemany(f'INSERT INTO "{relation.name}" VALUES (?)', relation.keys)  # noqa: S608
    assert con.execute(plan.sql, dict(plan.parameters)).fetchall() == [(1, 1), (2, 2), (4, 4)]
    assert "east" not in repr(plan)
    with pytest.raises(GatewayError, match="policy_error"):
        rewrite("SELECT id FROM sales.orders", catalog, P, (grant,), NOW)
    # A second unrestricted grant makes the relation unnecessary; no visible keys returned.
    unrestricted = replace(GRANTS[0], row_filter=None)
    plan = rewrite(
        "SELECT id FROM sales.orders", catalog, P, (grant, unrestricted), NOW, visible_sets=sets
    )
    assert not plan.visible_relations


@pytest.mark.security
@pytest.mark.req("07:E-01")
def test_numeric_policy_parameter_and_error_side_channel(con: duckdb.DuckDBPyConnection) -> None:
    from dataclasses import replace

    grant = replace(
        GRANTS[0],
        row_filter={
            "all": [
                {"col": str(ORDER_COLS[1].id), "op": "eq", "value": "east"},
                {"col": str(ORDER_COLS[4].id), "op": "lt", "value": 100},
            ]
        },
    )
    plan = rewrite(
        "SELECT CASE WHEN amount=999 THEN CAST('bad' AS INT) ELSE amount END "
        "FROM sales.orders ORDER BY id",
        CATALOG,
        P,
        (grant,),
        NOW,
    )
    assert set(plan.parameters.values()) == {"east", 100}
    assert con.execute(plan.sql, dict(plan.parameters)).fetchall() == [(10,), (20,), (30,)]


@pytest.mark.security
@pytest.mark.req("07:E-32")
def test_gateway_preflight_finite_caps_and_malformed_input() -> None:
    from dataclasses import replace
    from typing import cast

    for principal, purpose, sql, max_rows, code in (
        (P, "write", "SELECT 1", 1, "policy_error"),
        (replace(P, user_id=None), "query", "SELECT 1", 1, "policy_error"),
        (replace(P, channel="agent"), "export", "SELECT 1", 1, "policy_error"),
        (replace(P, channel="agent"), "query", "SELECT " + " " * 20001, 1, "input_too_large"),
        (P, "query", cast(str, 123), 1, "syntax_error"),
    ):
        with pytest.raises(GatewayError, match=code):
            rewrite(sql, {}, principal, (), NOW, purpose=purpose, max_rows=max_rows)


@pytest.mark.security
@pytest.mark.req("07:E-01")
def test_gateway_cross_source_limit_and_unknown_estimate_fail_closed() -> None:
    from dataclasses import replace

    owner = replace(P, account_role="owner")
    multi = {}
    for i in range(5):
        name = f"d{i}"
        ds = replace(DS, id=UUID(int=1000 + i), name=name, kind="federated")
        multi[f"sales.{name}"] = CatalogEntry(
            ds, (f"src_{name}", "public", "orders"), row_estimate=1
        )
    with pytest.raises(GatewayError, match="too_complex"):
        rewrite("SELECT 1 FROM sales.d0,sales.d1,sales.d2,sales.d3,sales.d4", multi, owner, (), NOW)
    multi["sales.d1"] = replace(multi["sales.d1"], row_estimate=None)
    with pytest.raises(GatewayError, match="cross_source_too_large"):
        rewrite("SELECT 1 FROM sales.d0,sales.d1", multi, owner, (), NOW)


@pytest.mark.security
@pytest.mark.req("07:E-32")
@pytest.mark.parametrize(
    ("sql", "code"),
    [
        ("SELECT * FROM range(1.5,10)", "function_not_allowed"),
        ("SELECT * FROM range(1,9999999999999999999)", "function_not_allowed"),
        (
            "SELECT * FROM generate_series(DATE 'bad', DATE '2026-01-01', INTERVAL 1 DAY)",
            "function_not_allowed",
        ),
        (
            "SELECT * FROM generate_series(DATE '2026-01-01T00:00:00', "
            "DATE '2026-01-02', INTERVAL 1 DAY)",
            "function_not_allowed",
        ),
        (
            "SELECT * FROM generate_series(DATE '2026-02-01', DATE '2026-01-01', INTERVAL 1 DAY)",
            "function_not_allowed",
        ),
        (
            "SELECT * FROM generate_series(DATE '2026-01-01', "
            "DATE '2026-01-02', INTERVAL '0.5' DAY)",
            "function_not_allowed",
        ),
        ("SELECT * FROM (range(1,2))", "function_not_allowed"),
    ],
)
def test_series_invalid_constants(sql: str, code: str) -> None:
    with pytest.raises(GatewayError) as info:
        rewrite(sql, CATALOG, P, GRANTS, NOW)
    assert info.value.code == code


@pytest.mark.security
@pytest.mark.req("07:E-32")
def test_output_selfcheck_refuses_generated_anomalies() -> None:
    from datafoundation.gateway.rewrite import _verify_output

    for forged in (
        "SELECT * FROM unknown",
        "SELECT * FROM memory.main.tenant_b AS __src",
        "SELECT * FROM __cte_0",
        "SELECT * FROM __vis_0 AS __v",
        "SELECT 1; SELECT 2",
        "DELETE FROM memory.main.orders_physical",
        "SELECT $df_p_9",
        "SELECT (",
    ):
        with pytest.raises(GatewayError, match="internal_error"):
            _verify_output(forged, {}, {}, [])
    _verify_output("SELECT 1", {}, {}, [])


@pytest.mark.security
@pytest.mark.req("07:E-01")
def test_required_filters_membership_and_limits(con: duckdb.DuckDBPyConnection) -> None:
    restricted = {"sales.orders": CatalogEntry(DS, ("memory", "main", "orders_physical"), ("id",))}
    plan = rewrite(
        "SELECT id FROM sales.orders WHERE (id IN (1,2,3)) ORDER BY id LIMIT 999",
        restricted,
        P,
        GRANTS,
        NOW,
        max_rows=1,
    )
    assert plan.sql.endswith("LIMIT 2")
    assert con.execute(plan.sql, dict(plan.parameters)).fetchall() == [(1,), (2,)]
    with pytest.raises(GatewayError, match="required_filter_missing"):
        rewrite("SELECT id FROM sales.orders WHERE id IN (SELECT 1)", restricted, P, GRANTS, NOW)


@pytest.mark.security
@pytest.mark.req("07:E-32")
def test_output_security_projection_multiset_and_parameters_immutable() -> None:
    from collections import Counter

    from datafoundation.gateway.rewrite import (
        _authorize,
        _parse_single,
        _resolve_tables,
        _verify_output,
    )

    logical = _parse_single("SELECT id FROM sales.orders")
    authorized = _authorize(_resolve_tables(logical), CATALOG, P, GRANTS, NOW, "query", None)
    expected: Counter[tuple[str, ...]] = Counter({("memory", "main", "orders_physical"): 1})
    for query in (
        "SELECT id FROM memory.main.orders_physical AS __src",
        "SELECT * FROM (SELECT order_id FROM memory.main.orders_physical AS __src) AS x",
        "SELECT 1",
    ):
        with pytest.raises(GatewayError, match="internal_error"):
            _verify_output(query, authorized, {}, [], expected=expected)
    plan = rewrite("SELECT id FROM sales.orders", CATALOG, P, GRANTS, NOW)
    _verify_output(plan.sql, authorized, plan.parameters, [], expected=expected)
    with pytest.raises(TypeError):
        plan.parameters["df_p_0"] = "west"  # type: ignore[index]


@pytest.mark.security
@pytest.mark.req("07:E-01")
def test_required_left_inner_on_and_outer_on_not_sufficient(con: duckdb.DuckDBPyConnection) -> None:
    restricted = dict(CATALOG)
    restricted["sales.orders"] = CatalogEntry(DS, ("memory", "main", "orders_physical"), ("id",))
    sql = "SELECT o.id FROM sales.orders o JOIN sales.customers c ON o.id=1 AND o.id=c.id"
    plan = rewrite(sql, restricted, P, GRANTS, NOW)
    assert con.execute(plan.sql, dict(plan.parameters)).fetchall() == [(1,)]
    with pytest.raises(GatewayError, match="required_filter_missing"):
        rewrite(sql.replace("JOIN", "LEFT JOIN"), restricted, P, GRANTS, NOW)


@pytest.mark.security
@pytest.mark.req("07:E-01")
@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT id,phone,amount FROM sales.orders", (False, True, False)),
        ("SELECT id+1 AS id2,lower(phone) AS p FROM sales.orders", (False, True)),
        ("WITH x AS (SELECT id,phone FROM sales.orders) SELECT id,phone FROM x", (False, True)),
        (
            "SELECT id AS x FROM sales.orders UNION ALL "
            "SELECT length(phone) AS x FROM sales.orders",
            (True,),
        ),
        ("SELECT count(*) AS n,sum(amount) AS total FROM sales.orders", (False, False)),
        ("SELECT id AS x,phone AS x FROM sales.orders", (False, True)),
        (
            "SELECT id,(SELECT max(phone) FROM sales.orders) AS probe FROM sales.orders",
            (False, True),
        ),
    ],
)
def test_precise_output_mask_lineage(sql: str, expected: tuple[bool, ...]) -> None:
    plan = rewrite(sql, CATALOG, P, GRANTS, NOW)
    assert plan.output_masks == expected
    assert all(column != "secret" for _, column, _ in plan.referenced_columns)


@pytest.mark.security
@pytest.mark.req("07:E-01")
def test_audited_references_include_filter_and_hide_unreferenced_columns() -> None:
    plan = rewrite("SELECT id FROM sales.orders WHERE amount>10", CATALOG, P, GRANTS, NOW)
    assert plan.referenced_columns == (
        ("sales.orders", "amount", "visible"),
        ("sales.orders", "id", "visible"),
    )
    assert (
        rewrite("SELECT count(*) FROM sales.orders", CATALOG, P, GRANTS, NOW).referenced_columns
        == ()
    )
