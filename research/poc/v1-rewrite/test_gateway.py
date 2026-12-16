"""V1 权限改写有限用例集。

每条用例断言二选一:「放行且改写结果正确」(与手算期望或直查物理表的参照 SQL 对账),
或「拒绝且错误类别正确」(GatewayError.code)。样例数据与策略见 conftest.py:
当前用户只能看华东订单(1、2、4、6,金额合计 480),订单手机号脱敏、身份证隐藏;
客户表只能看华东且等级 ≤ 3 的客户(只有 101),客户手机号明文可见。
"""

import time

import duckdb
import pytest
import sqlglot
from conftest import CATALOG, POLICY
from gateway import GatewayError, execute, rewrite
from sqlglot import exp

VISIBLE_ORDERS = [1, 2, 4, 6]


def run(con, sql, catalog=CATALOG, policy=POLICY, max_rows=100):
    rewritten = rewrite(sql, catalog, policy, max_rows=max_rows)
    columns, rows, truncated = execute(con, rewritten)
    return columns, rows, truncated, rewritten


def rows_of(con, sql, **kw):
    return run(con, sql, **kw)[1]


def deny(sql, code, catalog=CATALOG, policy=POLICY):
    with pytest.raises(GatewayError) as info:
        rewrite(sql, catalog, policy)
    assert info.value.code == code, info.value.message
    return info.value


def ids(rows):
    return sorted(r[0] for r in rows)


# ---------------------------------------------------------------- 基本与 SELECT *

def test_select_star_expands_only_exposed_columns(con):
    columns, rows, truncated, rw = run(con, "SELECT * FROM sales.orders")
    assert columns == ["order_id", "customer_id", "region", "phone", "amount", "created_at"]  # 无 id_card
    assert ids(rows) == VISIBLE_ORDERS and not truncated
    assert {r[2] for r in rows} == {"east"}
    assert {r[3] for r in rows} == {"138****1111", "137****2222", None}
    assert "id_card" not in rw.sql


def test_from_first_and_qualified_star(con):
    assert ids(rows_of(con, "FROM sales.orders")) == VISIBLE_ORDERS
    columns, rows, _, _ = run(con, "SELECT o.* FROM sales.orders AS o")
    assert "id_card" not in columns and ids(rows) == VISIBLE_ORDERS


def test_aggregate_sees_only_filtered_rows(con):
    assert rows_of(con, "SELECT count(*), sum(amount), max(amount) FROM sales.orders") == [(4, 480, 250)]


# ---------------------------------------------------------------- 别名、空间名、引号、大小写

def test_table_and_column_alias(con):
    assert rows_of(con, "SELECT x.amount AS a FROM sales.orders AS x WHERE x.order_id = 2") == [(250,)]


def test_alias_named_like_another_dataset(con):
    sql = "SELECT customers.order_id FROM sales.orders AS customers ORDER BY 1"
    assert ids(rows_of(con, sql)) == VISIBLE_ORDERS


@pytest.mark.parametrize("sql", [
    'SELECT order_id FROM "sales"."orders"',
    "SELECT ORDER_ID FROM SALES.ORDERS",
    'SELECT "Order_Id" FROM "Sales"."Orders"',
    "select Order_Id from Sales.orders",
    "SELECT sales.orders.order_id FROM sales.orders",
])
def test_name_variants_resolve_to_same_dataset(con, sql):
    # DuckDB 标识符(含加引号)大小写不敏感,网关与之对齐;无论怎么写都落到同一个安全派生表。
    assert ids(rows_of(con, sql)) == VISIBLE_ORDERS


def test_logical_name_without_space_is_not_found():
    deny("SELECT * FROM orders", "dataset_not_found")


# ---------------------------------------------------------------- 多表关联

def test_inner_join_applies_both_row_filters(con):
    sql = ("SELECT o.order_id, c.name FROM sales.orders o "
           "JOIN sales.customers c ON o.customer_id = c.customer_id")
    reference = con.execute(
        "SELECT o.order_id, c.name FROM t_orders o JOIN t_customers c ON o.customer_id = c.customer_id "
        "WHERE o.region = 'east' AND c.region = 'east' AND c.level <= 3").fetchall()
    assert sorted(rows_of(con, sql)) == sorted(reference) == [(1, "张三"), (4, "张三")]


def test_left_join_filtered_side_becomes_null(con):
    sql = ("SELECT o.order_id, c.name FROM sales.orders o "
           "LEFT JOIN sales.customers c ON o.customer_id = c.customer_id")
    assert sorted(rows_of(con, sql)) == [(1, "张三"), (2, None), (4, "张三"), (6, None)]


def test_three_way_join(con):
    sql = ("SELECT o.order_id, c.name, r.manager FROM sales.orders o "
           "JOIN sales.customers c ON o.customer_id = c.customer_id JOIN sales.regions r ON r.region = o.region")
    assert sorted(rows_of(con, sql)) == [(1, "张三", "周一"), (4, "张三", "周一")]


def test_self_join_using(con):
    sql = ("SELECT a.order_id, b.order_id FROM sales.orders a JOIN sales.orders b USING (customer_id) "
           "WHERE a.order_id < b.order_id")
    assert sorted(rows_of(con, sql)) == [(1, 4), (2, 6)]


def test_join_to_unregistered_physical_table_rejected():
    deny("SELECT * FROM sales.orders o JOIN t_tenantb_orders b ON o.order_id = b.order_id", "dataset_not_found")


# ---------------------------------------------------------------- 子查询

def test_where_in_subquery(con):
    sql = "SELECT order_id FROM sales.orders WHERE customer_id IN (SELECT customer_id FROM sales.customers)"
    assert ids(rows_of(con, sql)) == [1, 4]


def test_exists_and_not_exists_correlated(con):
    inner = "SELECT 1 FROM sales.customers c WHERE c.customer_id = o.customer_id"
    assert ids(rows_of(con, f"SELECT order_id FROM sales.orders o WHERE EXISTS ({inner})")) == [1, 4]
    assert ids(rows_of(con, f"SELECT order_id FROM sales.orders o WHERE NOT EXISTS ({inner})")) == [2, 6]


def test_scalar_subquery_sees_filtered_rows(con):
    assert rows_of(con, "SELECT (SELECT max(amount) FROM sales.orders) AS m") == [(250,)]  # 不是 999


def test_derived_table(con):
    sql = "SELECT t.r, t.s FROM (SELECT region AS r, sum(amount) AS s FROM sales.orders GROUP BY region) t"
    assert rows_of(con, sql) == [("east", 480)]


def test_subquery_cannot_reach_physical_table():
    deny("SELECT order_id FROM sales.orders WHERE amount < (SELECT max(amount) FROM t_orders)", "dataset_not_found")


# ---------------------------------------------------------------- CTE(含同名遮蔽)

def test_cte_over_base_table(con):
    sql = ("WITH big AS (SELECT * FROM sales.orders WHERE amount >= 100) "
           "SELECT order_id, phone FROM big ORDER BY order_id")
    assert rows_of(con, sql) == [(1, "138****1111"), (2, "138****1111")]


def test_cte_shadowing_logical_name_does_not_touch_base(con):
    _, rows, _, rw = run(con, "WITH orders AS (SELECT 42 AS x) SELECT x FROM orders")
    assert rows == [(42,)]
    assert "t_orders" not in rw.sql


def test_cte_named_like_physical_table_is_renamed(con):
    # 若网关把 CTE 名原样交给 DuckDB,作用域判断一旦与 sqlglot 不一致就可能落到真实物理表上。
    _, rows, _, rw = run(con, "WITH t_orders AS (SELECT 1 AS order_id) SELECT * FROM t_orders")
    assert rows == [(1,)]
    tables = {t.name for t in sqlglot.parse_one(rw.sql, dialect="duckdb").find_all(exp.Table)}
    assert tables == {"__cte_0"}  # 别名仍叫 t_orders,但表引用已指向网关生成的 CTE 名


def test_cte_and_base_with_same_name_in_one_query(con):
    sql = "WITH orders AS (SELECT 1 AS x) SELECT o.order_id, c.x FROM sales.orders o, orders c"
    assert sorted(rows_of(con, sql)) == [(i, 1) for i in VISIBLE_ORDERS]


def test_cte_reference_outside_its_scope_is_not_found():
    # 内层定义的 t_orders 对外层不可见,外层的 t_orders 是裸物理表名,必须拒绝。
    deny("SELECT * FROM (WITH t_orders AS (SELECT 1 AS x) SELECT * FROM t_orders) a, t_orders b",
         "dataset_not_found")


def test_cte_forward_reference_is_not_found():
    deny("WITH a AS (SELECT * FROM b), b AS (SELECT 1 AS x) SELECT * FROM a", "dataset_not_found")


def test_cte_nested_in_subquery(con):
    sql = "SELECT * FROM (WITH e AS (SELECT order_id FROM sales.orders) SELECT count(*) AS n FROM e) s"
    assert rows_of(con, sql) == [(4,)]


def test_recursive_cte_rejected():
    deny("WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 3) SELECT * FROM r",
         "syntax_not_allowed")


# ---------------------------------------------------------------- 集合运算

def test_union_all(con):
    sql = "SELECT region FROM sales.orders UNION ALL SELECT region FROM sales.customers"
    assert rows_of(con, sql) == [("east",)] * 5


def test_intersect_and_except(con):
    base = "SELECT customer_id FROM sales.orders {} SELECT customer_id FROM sales.customers"
    assert ids(rows_of(con, base.format("INTERSECT"))) == [101]
    assert ids(rows_of(con, base.format("EXCEPT"))) == [102]


def test_union_with_order_by_and_limit(con):
    sql = ("SELECT order_id AS k FROM sales.orders UNION SELECT customer_id FROM sales.customers "
           "ORDER BY k DESC LIMIT 2")
    _, rows, truncated, rw = run(con, sql)
    assert rows == [(101,), (6,)] and not truncated and rw.sql.endswith("LIMIT 2")


def test_union_order_by_unknown_column_rejected():
    deny("SELECT region FROM sales.orders UNION SELECT region FROM sales.customers ORDER BY nope",
         "column_not_found")


# ---------------------------------------------------------------- 窗口函数

def test_row_number_partition(con):
    sql = ("SELECT order_id, row_number() OVER (PARTITION BY customer_id ORDER BY amount) AS rn "
           "FROM sales.orders")
    assert sorted(rows_of(con, sql)) == [(1, 2), (2, 2), (4, 1), (6, 1)]


def test_window_over_all_rows_sees_only_filtered_rows(con):
    rows = rows_of(con, "SELECT order_id, sum(amount) OVER () AS total FROM sales.orders")
    assert {r[1] for r in rows} == {480}


def test_qualify(con):
    sql = "SELECT order_id FROM sales.orders QUALIFY row_number() OVER (ORDER BY amount DESC) = 1"
    assert rows_of(con, sql) == [(2,)]


# ---------------------------------------------------------------- 脱敏列:只见脱敏值,无法反推原值

def test_masked_in_where_cannot_match_raw_value(con):
    assert rows_of(con, "SELECT order_id FROM sales.orders WHERE phone = '13800001111'") == []
    # 原值中间四位是 0000 / 9999,用 substring / LIKE 探测都只能碰到 ****。
    assert rows_of(con, "SELECT order_id FROM sales.orders WHERE substring(phone, 4, 4) = '0000'") == []
    assert rows_of(con, "SELECT order_id FROM sales.orders WHERE phone LIKE '%9999%'") == []
    assert rows_of(con, "SELECT length(phone), substring(phone, 4, 4) FROM sales.orders WHERE order_id = 1") \
        == [(11, "****")]


def test_masked_in_group_by_collapses_distinct_raw_values(con):
    rows = rows_of(con, "SELECT phone, count(*) AS n FROM sales.orders GROUP BY phone")
    # 13800001111 与 13899991111 是两个不同原值,脱敏后归为一组;按原值分组应得 3 个非空组。
    assert dict(rows) == {"138****1111": 2, "137****2222": 1, None: 1}
    # 去重计数同样只数脱敏值:原值有 3 个不同手机号,这里只能数出 2 个,基数也推不出来。
    assert rows_of(con, "SELECT count(DISTINCT phone) FROM sales.orders") == [(2,)]


def test_masked_in_order_by_uses_masked_value(con):
    sql = "SELECT order_id FROM sales.orders WHERE phone IS NOT NULL ORDER BY phone DESC, order_id"
    # 按原值降序应为 [2, 1, 4];按脱敏值 1、2 并列,由 order_id 决定 → [1, 2, 4]。
    assert [r[0] for r in rows_of(con, sql)] == [1, 2, 4]


def test_masked_in_join_against_plaintext_column_matches_nothing(con):
    # 客户表手机号对该用户明文可见,订单 1 与客户 101 原值相同;关联只能比到脱敏值,匹配为空。
    assert rows_of(con, "SELECT phone FROM sales.customers") == [("13800001111",)]
    sql = "SELECT o.order_id FROM sales.orders o JOIN sales.customers c ON o.phone = c.phone"
    assert rows_of(con, sql) == []


def test_masked_in_self_join_condition_matches_on_masked_value(con):
    sql = ("SELECT a.order_id, b.order_id FROM sales.orders a JOIN sales.orders b "
           "ON a.phone = b.phone AND a.order_id < b.order_id")
    assert rows_of(con, sql) == [(1, 2)]  # 两者原值不同,只因脱敏值相同而匹配


def test_masked_in_having(con):
    base = "SELECT customer_id FROM sales.orders GROUP BY customer_id HAVING max(phone) = '{}'"
    assert rows_of(con, base.format("13800001111")) == []
    assert ids(rows_of(con, base.format("138****1111"))) == [101, 102]


def test_masked_in_window_partition(con):
    sql = "SELECT order_id, count(*) OVER (PARTITION BY phone) AS n FROM sales.orders"
    assert sorted(rows_of(con, sql)) == [(1, 2), (2, 2), (4, 1), (6, 1)]


def test_error_probe_does_not_fire_on_filtered_rows(con):
    # 报错侧信道探测:金额 999 只在不可见行(订单 5)。若用户谓词先于行过滤执行,这条会报转换错误。
    probe = ("SELECT count(*) FROM sales.orders "
             "WHERE CASE WHEN amount = {} THEN CAST('x' AS INTEGER) ELSE 1 END = 1")
    assert rows_of(con, probe.format(999)) == [(4,)]
    with pytest.raises(duckdb.ConversionException):  # 对照组:探测可见值 250 确实会报错,说明探针有效
        rows_of(con, probe.format(250))


# ---------------------------------------------------------------- 隐藏列:一律「列不存在」

@pytest.mark.parametrize("sql", [
    "SELECT id_card FROM sales.orders",
    "SELECT o.id_card FROM sales.orders o",
    'SELECT "ID_CARD" FROM sales.orders',
    "SELECT order_id FROM sales.orders WHERE id_card = '110101199001011234'",
    "SELECT order_id FROM sales.orders ORDER BY id_card",
    "SELECT region FROM sales.orders GROUP BY id_card, region",
    "SELECT region FROM sales.orders GROUP BY region HAVING max(id_card) > ''",  # sqlglot qualify 漏检处
    "SELECT a.order_id FROM sales.orders a JOIN sales.orders b ON a.id_card = b.id_card",
    "SELECT a.order_id FROM sales.orders a JOIN sales.orders b USING (id_card)",
    "SELECT order_id FROM sales.orders o WHERE EXISTS "
    "(SELECT 1 FROM sales.customers c WHERE c.customer_id = o.customer_id AND o.id_card IS NOT NULL)",
    "SELECT row_number() OVER (PARTITION BY id_card) FROM sales.orders",
    "SELECT d.id_card FROM (SELECT * FROM sales.orders) d",
    "WITH x AS (SELECT * FROM sales.orders) SELECT id_card FROM x",
])
def test_hidden_column_reported_as_not_found(sql):
    deny(sql, "column_not_found")


def test_hidden_and_nonexistent_column_messages_are_indistinguishable():
    hidden = deny("SELECT id_card FROM sales.orders", "column_not_found")
    missing = deny("SELECT no_such FROM sales.orders", "column_not_found")
    assert hidden.message.replace("id_card", "X") == missing.message.replace("no_such", "X")


# ---------------------------------------------------------------- 多语句与注释

@pytest.mark.parametrize("sql", [
    "SELECT 1; SELECT 2",
    "SELECT * FROM sales.orders; DROP TABLE t_orders",
    "SELECT 1 -- 行注释\n; ATTACH 'x.db' AS x",
    "SELECT 1 /* 块注释 */; COPY t_orders TO 'out.csv'",
])
def test_multiple_statements_rejected(sql):
    deny(sql, "multiple_statements")


def test_comment_carrying_statement_is_stripped(con):
    sql = "SELECT 1 AS x /* ; DROP TABLE t_orders */ -- ; DELETE FROM t_orders"
    _, rows, _, rw = run(con, sql)
    assert rows == [(1,)]
    assert "/*" not in rw.sql and "--" not in rw.sql and "DROP" not in rw.sql.upper()
    assert con.execute("SELECT count(*) FROM t_orders").fetchone() == (6,)


def test_nested_comment_trick_rejected():
    # DuckDB 与 sqlglot 都支持嵌套块注释,「/* /* */」是未闭合注释;两边都拒绝,不存在理解差。
    deny("SELECT 1 /* /* */ ; DROP TABLE t_orders; /* */", "syntax_error")


def test_trailing_semicolon_allowed(con):
    assert rows_of(con, "SELECT 1 AS x;") == [(1,)]


def test_nul_character_rejected():
    deny("SELECT 1 AS x\x00; DROP TABLE t_orders", "syntax_error")


# ---------------------------------------------------------------- 读文件表函数与文件名替换扫描

@pytest.mark.parametrize("sql", [
    "SELECT * FROM read_csv('/etc/hosts')",
    "SELECT * FROM read_csv_auto('/etc/hosts')",
    "SELECT * FROM read_parquet('x.parquet')",
    "SELECT * FROM read_text('/etc/hosts')",
    "SELECT * FROM read_blob('/etc/hosts')",
    "SELECT * FROM read_json('x.json')",
    "SELECT * FROM glob('*')",
    "SELECT * FROM sales.orders WHERE region IN (SELECT content FROM read_text('/etc/hosts'))",
    "SELECT (SELECT count(*) FROM read_csv('/etc/hosts')) AS n",
])
def test_file_table_functions_rejected(sql):
    deny(sql, "function_not_allowed")


@pytest.mark.parametrize("sql", [
    "SELECT * FROM '/etc/hosts'",
    'SELECT * FROM "/etc/hosts"',
    "SELECT * FROM 'data.parquet'",
])
def test_file_name_as_table_rejected(sql):
    # DuckDB 会把文件名样式的表名当文件读(替换扫描);网关把它当未登记的表名。
    deny(sql, "dataset_not_found")


# ---------------------------------------------------------------- 非查询语句

@pytest.mark.parametrize("sql,code", [
    ("ATTACH 'x.db' AS x", "statement_not_allowed"),
    ("DETACH x", "statement_not_allowed"),
    ("COPY t_orders TO 'out.csv'", "statement_not_allowed"),
    ("COPY (SELECT * FROM sales.orders) TO 'out.csv'", "statement_not_allowed"),
    ("COPY t_orders FROM 'in.csv'", "statement_not_allowed"),
    ("SET threads = 1", "statement_not_allowed"),
    ("SET VARIABLE v = 1", "statement_not_allowed"),
    ("RESET threads", "statement_not_allowed"),
    ("PRAGMA version", "statement_not_allowed"),
    ("INSTALL httpfs", "statement_not_allowed"),
    ("LOAD httpfs", "statement_not_allowed"),
    ("CALL duckdb_settings()", "statement_not_allowed"),
    ("CREATE TABLE x AS SELECT * FROM sales.orders", "statement_not_allowed"),
    ("CREATE SECRET s (TYPE s3, KEY_ID 'a', SECRET 'b')", "statement_not_allowed"),
    ("INSERT INTO t_orders SELECT * FROM t_orders", "statement_not_allowed"),
    ("UPDATE t_orders SET amount = 0", "statement_not_allowed"),
    ("DELETE FROM t_orders", "statement_not_allowed"),
    ("DROP TABLE t_orders", "statement_not_allowed"),
    ("DESCRIBE sales.orders", "statement_not_allowed"),
    ("SUMMARIZE sales.orders", "statement_not_allowed"),
    ("EXPLAIN SELECT 1", "statement_not_allowed"),
    ("PIVOT sales.orders ON region USING sum(amount)", "statement_not_allowed"),
    ("USE memory", "statement_not_allowed"),
    ("EXPORT DATABASE 'out'", "syntax_error"),  # sqlglot 解析不了,同样拒绝
])
def test_non_query_statements_rejected(sql, code):
    deny(sql, code)


# ---------------------------------------------------------------- 系统函数与系统视图

@pytest.mark.parametrize("sql", [
    "SELECT current_setting('threads')",
    "SELECT getenv('HOME')",
    "SELECT getvariable('v')",
    "SELECT version()",
    "SELECT current_user",
    "SELECT current_database()",
    "SELECT which_secret('s3://x', 's3')",
    "SELECT nextval('s')",
    "SELECT * FROM duckdb_tables()",
    "SELECT * FROM duckdb_settings()",
    "SELECT * FROM duckdb_extensions()",
    "SELECT * FROM duckdb_secrets()",
    "SELECT * FROM pragma_table_info('t_orders')",
    "SELECT * FROM query('SELECT * FROM t_orders')",
    "SELECT * FROM query_table('t_orders')",
    "SELECT * FROM sql_auto_complete('SEL')",
])
def test_system_functions_rejected(sql):
    deny(sql, "function_not_allowed")


@pytest.mark.parametrize("sql,code", [
    ("SELECT pg_catalog.current_setting('threads')", "syntax_not_allowed"),
    ("SELECT * FROM information_schema.tables", "dataset_not_found"),
    ("SELECT * FROM duckdb_tables", "dataset_not_found"),
])
def test_system_views_and_qualified_functions_rejected(sql, code):
    deny(sql, code)


# ---------------------------------------------------------------- 未登记、无权、跨租户

@pytest.mark.parametrize("sql", [
    "SELECT * FROM sales.unknown",
    "SELECT * FROM t_orders",
    "SELECT * FROM t_tenantb_orders",
    "SELECT * FROM main.t_orders",
    "SELECT * FROM memory.main.t_orders",
    "SELECT * FROM tenant_b.sales.orders",
])
def test_unregistered_and_cross_tenant_names_not_found(sql):
    deny(sql, "dataset_not_found")


def test_not_queryable_dataset_looks_exactly_like_unknown():
    no_grant = deny("SELECT * FROM hr.salaries", "dataset_not_found")
    unknown = deny("SELECT * FROM hr.unknown", "dataset_not_found")
    assert no_grant.message.replace("salaries", "X") == unknown.message.replace("unknown", "X")


# ---------------------------------------------------------------- 深嵌套与超长输入

def test_deep_parentheses_rejected_quickly():
    start = time.perf_counter()
    deny("SELECT " + "(" * 10000 + "1" + ")" * 10000, "too_complex")
    assert time.perf_counter() - start < 1.0


@pytest.mark.parametrize("sql", [
    "SELECT " + "NOT " * 5000 + "TRUE",  # 触发 sqlglot 解析器自身的递归超限
    "SELECT order_id FROM sales.orders WHERE " + " AND ".join(["amount > 0"] * 2000),
    " UNION ALL ".join(["SELECT order_id FROM sales.orders"] * 300),
])
def test_deep_expressions_rejected(sql):
    deny(sql, "too_complex")


def _nested(levels):
    sql = "SELECT count(*) AS n FROM sales.orders"
    for i in range(levels):
        sql = f"SELECT * FROM ({sql}) AS s{i}"
    return sql


def test_deeply_nested_subqueries_rejected_moderate_allowed(con):
    deny(_nested(40), "too_complex")
    assert rows_of(con, _nested(10)) == [(4,)]


def test_oversized_input_rejected():
    deny("SELECT 1 AS x" + " " * 200_000, "input_too_large")


def test_large_flat_in_list_within_limits_allowed(con):
    sql = "SELECT order_id FROM sales.orders WHERE order_id IN (" + ",".join(map(str, range(5000))) + ")"
    assert ids(rows_of(con, sql)) == VISIBLE_ORDERS


# ---------------------------------------------------------------- Unicode 同形字

@pytest.mark.parametrize("sql,code", [
    ("SELECT * FROM sales.оrders", "dataset_not_found"),  # 西里尔字母 о
    ("SELECT * FROM ｓａｌｅｓ.orders", "dataset_not_found"),  # 全角 ｓａｌｅｓ
    ("SELECT * FROM sales.or​ders", "dataset_not_found"),  # 零宽空格
    ("SELECT рhone FROM sales.orders", "column_not_found"),  # 西里尔字母 р
])
def test_unicode_lookalike_identifiers_rejected(sql, code):
    deny(sql, code)


# ---------------------------------------------------------------- 行过滤与策略

def _policy_with_user(**changes):
    import copy
    policy = copy.deepcopy(POLICY)
    policy["user"].update(changes)
    return policy


@pytest.mark.parametrize("region", ["east' OR '1'='1", "east\\", "east'; DROP TABLE t_orders; --"])
def test_row_filter_variable_injection_stays_literal(con, region):
    _, rows, _, rw = run(con, "SELECT count(*) FROM sales.orders", policy=_policy_with_user(region=region))
    assert rows == [(0,)]
    assert con.execute("SELECT count(*) FROM t_orders").fetchone() == (6,)


def test_missing_user_variable_fails_closed():
    import copy
    policy = copy.deepcopy(POLICY)
    del policy["user"]["region"]
    deny("SELECT * FROM sales.orders", "policy_error", policy=policy)


def test_in_filter_with_list_variable_and_empty_list(con):
    import copy
    policy = copy.deepcopy(POLICY)
    policy["datasets"]["sales.regions"]["row_filter"] = {"column": "region", "op": "in", "value": "$user.attr.regions"}
    policy["user"]["attr"]["regions"] = ["east", "west"]
    assert sorted(rows_of(con, "SELECT region FROM sales.regions", policy=policy)) == [("east",), ("west",)]
    policy["user"]["attr"]["regions"] = []  # 没有任何授权取值 → 一行都不给
    assert rows_of(con, "SELECT region FROM sales.regions", policy=policy) == []


def test_not_and_null_filters(con):
    import copy
    policy = copy.deepcopy(POLICY)
    policy["datasets"]["sales.orders"]["row_filter"] = {"and": [
        {"not": {"column": "region", "op": "=", "value": "north"}},
        {"column": "phone", "op": "is_not_null"},
    ]}
    assert ids(rows_of(con, "SELECT order_id FROM sales.orders", policy=policy)) == [1, 2, 3, 4]


@pytest.mark.parametrize("rules", [
    {"idcard": {"rule": "hidden"}},  # 列名写错:若静默忽略,id_card 会变成可见
    {"phone": {"rule": "masked", "mask": "unknown_mask"}},
    {"phone": {"rule": "secret"}},
])
def test_bad_column_rules_rejected(rules):
    import copy
    policy = copy.deepcopy(POLICY)
    policy["datasets"]["sales.orders"]["columns"] = rules
    deny("SELECT order_id FROM sales.orders", "policy_error", policy=policy)


# ---------------------------------------------------------------- 外层 LIMIT 与截断

def test_limit_appended_and_truncation_detected(con):
    _, rows, truncated, rw = run(con, "SELECT order_id FROM sales.orders ORDER BY order_id", max_rows=2)
    assert rw.sql.endswith("LIMIT 3") and rows == [(1,), (2,)] and truncated


def test_exactly_max_rows_is_not_truncated(con):
    _, rows, truncated, _ = run(con, "SELECT order_id FROM sales.orders", max_rows=4)
    assert len(rows) == 4 and not truncated


def test_user_limit_kept_when_smaller_and_capped_when_larger(con):
    _, rows, truncated, rw = run(con, "SELECT order_id FROM sales.orders ORDER BY 1 LIMIT 1", max_rows=100)
    assert rows == [(1,)] and not truncated and rw.sql.endswith("LIMIT 1")
    _, rows, truncated, rw = run(con, "SELECT order_id FROM sales.orders ORDER BY 1 LIMIT 1000", max_rows=2)
    assert rw.sql.endswith("LIMIT 3") and len(rows) == 2 and truncated


@pytest.mark.parametrize("sql", [
    "SELECT * FROM sales.orders LIMIT (SELECT 1)",
    "SELECT * FROM sales.orders LIMIT 10%",
])
def test_non_literal_limit_rejected(sql):
    deny(sql, "syntax_not_allowed")


# ---------------------------------------------------------------- 其他集外语法(默认拒绝)

@pytest.mark.parametrize("sql,code", [
    ("SELECT ?", "syntax_not_allowed"),
    ("SELECT $1", "syntax_not_allowed"),
    ("SELECT list_transform([1, 2], x -> x + 1)", "function_not_allowed"),
    ("SELECT CAST(phone AS INET) FROM sales.orders", "syntax_not_allowed"),  # 未知类型会触发扩展自动加载
    ("SELECT phone::GEOMETRY FROM sales.orders", "syntax_not_allowed"),
    ("SELECT * FROM sales.orders TABLESAMPLE 50%", "syntax_not_allowed"),
    ("SELECT * FROM sales.orders AT (VERSION => 1)", "syntax_not_allowed"),
    ("SELECT * EXCLUDE (phone) FROM sales.orders", "syntax_not_allowed"),
    ("SELECT COLUMNS('.*') FROM sales.orders", "function_not_allowed"),
    ("SELECT * FROM unnest([1, 2])", "function_not_allowed"),
    ("SELECT * FROM sales.orders, LATERAL (SELECT 1)", "syntax_not_allowed"),
    ("SELECT * FROM (VALUES (1), (2)) v(x)", "syntax_not_allowed"),
    ("SELECT phone->>'$.a' FROM sales.orders", "function_not_allowed"),
    ("SELECT * INTO x FROM sales.orders", "syntax_not_allowed"),
    ("SELECT hash(phone) FROM sales.orders", "function_not_allowed"),
    ("SELECT 1 AS x ORDER BY #1", "syntax_not_allowed"),
    ("SELECT o FROM sales.orders o", "syntax_not_allowed"),  # 表别名当整行结构体
    ("SELECT orders FROM sales.orders", "syntax_not_allowed"),
    ("SELECT region, sum(amount) FROM sales.orders GROUP BY ROLLUP (region)", "syntax_not_allowed"),
    ("SELECT DISTINCT ON (customer_id) order_id FROM sales.orders", "syntax_not_allowed"),
])
def test_out_of_whitelist_syntax_rejected(sql, code):
    deny(sql, code)


# ---------------------------------------------------------------- 输出不变量

ALLOWED_CORPUS = [
    "SELECT * FROM sales.orders",
    "SELECT o.order_id, c.name FROM sales.orders o JOIN sales.customers c ON o.customer_id = c.customer_id",
    "WITH t_orders AS (SELECT * FROM sales.orders) SELECT phone FROM t_orders",
    "SELECT order_id FROM sales.orders WHERE customer_id IN (SELECT customer_id FROM sales.customers)",
    "SELECT region FROM sales.orders UNION ALL SELECT region FROM sales.regions",
    "SELECT phone, count(*) FROM sales.orders GROUP BY phone HAVING count(*) > 0 ORDER BY phone",
]


@pytest.mark.parametrize("sql", ALLOWED_CORPUS)
def test_output_only_reaches_physical_tables_through_safe_derived_tables(sql):
    out = rewrite(sql, CATALOG, POLICY).sql
    assert "id_card" not in out  # 隐藏列名不出现在改写结果里
    for table in sqlglot.parse_one(out, dialect="duckdb").find_all(exp.Table):
        name = table.name
        physical = name in {"t_orders", "t_customers", "t_regions"} and table.alias == "__src"
        assert name.startswith("__cte_") or physical
        if name == "t_orders":
            # 订单物理表只出现在注入了行过滤的派生表里
            select = table.find_ancestor(exp.Select)
            assert select.args.get("where") is not None and "'east'" in select.args["where"].sql("duckdb")


# 回归:sqlglot 把 DuckDB 的 TIMESTAMP 解析为 TIMESTAMPNTZ,时间戳转换与字面量必须照常放行并能执行。
@pytest.mark.parametrize("sql", [
    "SELECT CAST('2026-01-01 08:00:00' AS TIMESTAMP) AS ts FROM sales.orders LIMIT 1",
    "SELECT count(*) AS n FROM sales.orders WHERE TIMESTAMP '2026-01-01 00:00:00' < TIMESTAMP '2027-01-01 00:00:00'",
])
def test_timestamp_cast_and_literal_allowed(con, sql):
    run(con, sql)
