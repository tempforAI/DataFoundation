"""在测试容器里准备「客户数据源」:MySQL 订单 100 万行、PostgreSQL 支付 100 万行 + 客户 10 万行,
并建只读账号 df_reader(模拟客户给的只读账号)。可重复执行:每次先删后建。

数据由 DuckDB 按行号哈希确定性生成,重复执行得到同样的数据。
PG 侧对 df_reader 打开 log_statement=all,用于从源端日志判断过滤条件是否下推。
"""

from __future__ import annotations

import time

import psycopg
import pymysql

from common import MY, MY_SRC_DB, PG, PG_SRC_DB, READER, ensure_extensions, new_duck

N_ORDERS = 1_000_000
N_CUSTOMERS = 100_000
# 确定性伪随机:行号哈希取模。hash() 返回 UBIGINT,列表下标要 BIGINT,故统一转换。
HM_MACRO = "CREATE OR REPLACE MACRO hm(x, n) AS (hash(x) % n)::BIGINT"


def setup_pg() -> None:
    admin = dict(host=PG["host"], port=PG["port"], user=PG["admin_user"], password=PG["admin_password"])
    with psycopg.connect(dbname="postgres", autocommit=True, **admin) as c:
        c.execute(f"DROP DATABASE IF EXISTS {PG_SRC_DB} WITH (FORCE)")
        c.execute(f"CREATE DATABASE {PG_SRC_DB}")
        if not c.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (READER["user"],)).fetchone():
            c.execute(f"CREATE ROLE {READER['user']} LOGIN PASSWORD '{READER['password']}'")
        # 只对只读账号记全部语句:灌数用管理员账号,不会刷屏
        c.execute(f"ALTER ROLE {READER['user']} SET log_statement = 'all'")
    with psycopg.connect(dbname=PG_SRC_DB, autocommit=True, **admin) as c:
        c.execute("""
            CREATE TABLE customers (
                customer_id INT PRIMARY KEY, name TEXT NOT NULL, region TEXT NOT NULL,
                level TEXT NOT NULL, created_at TIMESTAMP NOT NULL)""")
        c.execute("""
            CREATE TABLE payments (
                payment_id BIGINT PRIMARY KEY, order_id BIGINT NOT NULL, customer_id INT NOT NULL,
                paid_amount NUMERIC(12,2) NOT NULL, channel TEXT NOT NULL, paid_at TIMESTAMP NOT NULL)""")
    con = new_duck(load=("postgres",))
    con.execute(HM_MACRO)
    con.execute(f"ATTACH 'host={PG['host']} port={PG['port']} dbname={PG_SRC_DB} user={PG['admin_user']} "
                f"password={PG['admin_password']}' AS w (TYPE postgres)")
    t = time.perf_counter()
    con.execute(f"""
        INSERT INTO w.public.customers
        SELECT i::INT, 'customer_' || i,
               ['east','south','north','west','central'][1 + hm(i * 3, 5)],
               ['gold','silver','normal'][1 + hm(i * 5, 3)],
               TIMESTAMP '2024-01-01' + to_seconds(hm(i * 7, 730 * 86400))
        FROM range(1, {N_CUSTOMERS + 1}) r(i)""")
    con.execute(f"""
        INSERT INTO w.public.payments
        SELECT i, i, (1 + hm(i * 11, {N_CUSTOMERS}))::INT,
               (hm(i * 13, 100000) / 100.0)::DECIMAL(12,2),
               ['alipay','wechat','card','transfer'][1 + hm(i * 17, 4)],
               TIMESTAMP '2026-01-01' + to_seconds((i * 31.536)::BIGINT + 600)
        FROM range(1, {N_ORDERS + 1}) r(i)""")
    print(f"PG 灌数 {time.perf_counter() - t:.1f}s")
    con.close()
    with psycopg.connect(dbname=PG_SRC_DB, autocommit=True, **admin) as c:
        c.execute("CREATE INDEX ON payments (order_id)")
        c.execute("CREATE INDEX ON payments (paid_at)")
        c.execute("ANALYZE")
        c.execute(f"GRANT CONNECT ON DATABASE {PG_SRC_DB} TO {READER['user']}")
        c.execute(f"GRANT USAGE ON SCHEMA public TO {READER['user']}")
        c.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {READER['user']}")


def setup_mysql() -> None:
    admin = dict(host=MY["host"], port=MY["port"], user=MY["admin_user"], password=MY["admin_password"])
    c = pymysql.connect(autocommit=True, **admin)
    with c.cursor() as cur:
        cur.execute(f"DROP DATABASE IF EXISTS {MY_SRC_DB}")
        cur.execute(f"CREATE DATABASE {MY_SRC_DB}")
        cur.execute(f"""
            CREATE TABLE {MY_SRC_DB}.orders (
                order_id BIGINT PRIMARY KEY, customer_id INT NOT NULL, product_id INT NOT NULL,
                amount DECIMAL(12,2) NOT NULL, status VARCHAR(16) NOT NULL, region VARCHAR(16) NOT NULL,
                created_at DATETIME NOT NULL)""")
        cur.execute(f"CREATE USER IF NOT EXISTS '{READER['user']}'@'%' IDENTIFIED BY '{READER['password']}'")
        cur.execute(f"GRANT SELECT ON {MY_SRC_DB}.* TO '{READER['user']}'@'%'")
    c.close()
    con = new_duck(load=("mysql",))
    con.execute(HM_MACRO)
    con.execute(f"ATTACH 'host={MY['host']} port={MY['port']} database={MY_SRC_DB} user={MY['admin_user']} "
                f"password={MY['admin_password']}' AS w (TYPE mysql)")
    t = time.perf_counter()
    # 分批写入:单条 INSERT 100 万行在 MySQL 侧事务过大
    step = 200_000
    for lo in range(1, N_ORDERS + 1, step):
        hi = min(lo + step, N_ORDERS + 1)
        con.execute(f"""
            INSERT INTO w.{MY_SRC_DB}.orders
            SELECT i, (1 + hm(i * 11, {N_CUSTOMERS}))::INT, (1 + hm(i * 19, 5000))::INT,
                   (hm(i * 13, 100000) / 100.0)::DECIMAL(12,2),
                   ['paid','shipped','done','refund','cancel'][1 + hm(i * 23, 5)],
                   ['east','south','north','west','central'][1 + hm(i * 29, 5)],
                   TIMESTAMP '2026-01-01' + to_seconds((i * 31.536)::BIGINT)
            FROM range({lo}, {hi}) r(i)""")
    print(f"MySQL 灌数 {time.perf_counter() - t:.1f}s")
    con.close()
    c = pymysql.connect(autocommit=True, **admin)
    with c.cursor() as cur:
        cur.execute(f"CREATE INDEX idx_customer ON {MY_SRC_DB}.orders (customer_id)")
        cur.execute(f"CREATE INDEX idx_created ON {MY_SRC_DB}.orders (created_at)")
        cur.execute(f"ANALYZE TABLE {MY_SRC_DB}.orders")
        # 源端语句日志写进 mysql.general_log 表,供下推判断
        cur.execute("SET GLOBAL log_output = 'TABLE'")
        cur.execute("SET GLOBAL general_log = 'OFF'")
    c.close()


if __name__ == "__main__":
    ensure_extensions()
    setup_pg()
    setup_mysql()
    print("数据源准备完成")
