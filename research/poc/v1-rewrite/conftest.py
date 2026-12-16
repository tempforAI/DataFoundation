"""V1 实测夹具:DuckDB 内存库样例表 + 目录 + 主体策略。

样例数据刻意构造了几种「能检验改写是否真生效」的情形:
- 订单表 6 行,当前用户(华东)只应看到 4 行;另有一行不可见订单金额 999,用于报错侧信道探测。
- 两个不同手机号脱敏后相同(138****1111),用于证明 GROUP BY / ORDER BY 只按脱敏值工作。
- 客户表手机号对当前用户是明文可见,订单表手机号是脱敏;用于证明「拿明文表去关联脱敏列」反推不出来。
- t_tenantb_orders 是另一租户的物理表,存在于引擎里但不在目录里。
"""

import copy

import duckdb
import pytest

CATALOG = {
    "sales.orders": {
        "table": "t_orders",
        "columns": {
            "order_id": "INTEGER", "customer_id": "INTEGER", "region": "VARCHAR",
            "phone": "VARCHAR", "amount": "DECIMAL(10,2)", "id_card": "VARCHAR", "created_at": "DATE",
        },
    },
    "sales.customers": {
        "table": "t_customers",
        "columns": {"customer_id": "INTEGER", "name": "VARCHAR", "region": "VARCHAR",
                    "phone": "VARCHAR", "level": "INTEGER"},
    },
    "sales.regions": {
        "table": "t_regions",
        "columns": {"region": "VARCHAR", "manager": "VARCHAR"},
    },
    "hr.salaries": {  # 已登记但当前用户不可查询
        "table": "t_salaries",
        "columns": {"emp_id": "INTEGER", "salary": "DECIMAL(10,2)"},
    },
}

USER = {"id": "u-1", "region": "east", "roles": ["sales"], "attr": {"max_level": 3}}

POLICY = {
    "user": USER,
    "datasets": {
        "sales.orders": {
            "query": True,
            "row_filter": {"column": "region", "op": "=", "value": "$user.region"},
            "columns": {"phone": {"rule": "masked", "mask": "phone"}, "id_card": {"rule": "hidden"}},
        },
        "sales.customers": {
            "query": True,
            "row_filter": {"and": [
                {"column": "region", "op": "=", "value": "$user.region"},
                {"column": "level", "op": "<=", "value": "$user.attr.max_level"},
            ]},
            "columns": {},  # 客户手机号对该用户明文可见(用于关联反推用例)
        },
        "sales.regions": {"query": True, "row_filter": None, "columns": {}},
        "hr.salaries": {"query": False},
    },
}

SETUP_SQL = """
CREATE TABLE t_orders(order_id INTEGER, customer_id INTEGER, region VARCHAR, phone VARCHAR,
                      amount DECIMAL(10,2), id_card VARCHAR, created_at DATE);
INSERT INTO t_orders VALUES
  (1, 101, 'east',  '13800001111', 100.00, '110101199001011234', DATE '2024-01-05'),
  (2, 102, 'east',  '13899991111', 250.00, '110101199202022345', DATE '2024-01-20'),
  (3, 103, 'west',  '13912345678', 300.00, '110101199303033456', DATE '2024-02-01'),
  (4, 101, 'east',  '13700002222',  80.00, '110101199001011234', DATE '2024-02-15'),
  (5, 104, 'north', '13600003333', 999.00, '110101199404044567', DATE '2024-03-01'),
  (6, 102, 'east',  NULL,           50.00, '110101199202022345', DATE '2024-03-10');
CREATE TABLE t_customers(customer_id INTEGER, name VARCHAR, region VARCHAR, phone VARCHAR, level INTEGER);
INSERT INTO t_customers VALUES
  (101, '张三', 'east',  '13800001111', 3),
  (102, '李四', 'east',  '13899991111', 4),
  (103, '王五', 'west',  '13912345678', 2),
  (104, '赵六', 'north', '13600003333', 3),
  (105, '钱七', 'east',  '13500005555', 5);
CREATE TABLE t_regions(region VARCHAR, manager VARCHAR);
INSERT INTO t_regions VALUES ('east', '周一'), ('west', '吴二'), ('north', '郑三');
CREATE TABLE t_salaries(emp_id INTEGER, salary DECIMAL(10,2));
INSERT INTO t_salaries VALUES (1, 30000.00);
CREATE TABLE t_tenantb_orders(order_id INTEGER, phone VARCHAR);
INSERT INTO t_tenantb_orders VALUES (900, '18800008888');
"""


@pytest.fixture(scope="session")
def con():
    c = duckdb.connect()
    c.execute(SETUP_SQL)
    yield c
    c.close()


@pytest.fixture
def catalog():
    return copy.deepcopy(CATALOG)


@pytest.fixture
def policy():
    return copy.deepcopy(POLICY)
