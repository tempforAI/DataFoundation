"""改写开销基准:每类查询连续改写 N 次(默认 1000),输出平均、p50、p95 毫秒。

用法:python bench.py [次数]
只测网关改写(解析 → 白名单 → 授权 → 列校验 → 改写 → 生成 → 输出自检),不含 DuckDB 执行。
"""

import statistics
import sys
import time

import sqlglot
from conftest import CATALOG, POLICY
from gateway import rewrite

QUERIES = {
    "单表过滤": "SELECT order_id, amount FROM sales.orders WHERE amount > 50 ORDER BY amount DESC",
    "关联+子查询": (
        "SELECT o.order_id, c.name FROM sales.orders o JOIN sales.customers c ON o.customer_id = c.customer_id "
        "WHERE o.amount > (SELECT avg(amount) FROM sales.orders) AND EXISTS "
        "(SELECT 1 FROM sales.regions r WHERE r.region = o.region)"
    ),
    "CTE+窗口+集合": (
        "WITH m AS (SELECT customer_id, date_trunc('month', created_at) AS mon, sum(amount) AS s "
        "FROM sales.orders GROUP BY ALL), r AS (SELECT *, rank() OVER (PARTITION BY mon ORDER BY s DESC) AS rk FROM m) "
        "SELECT customer_id, mon, s FROM r WHERE rk <= 3 UNION ALL SELECT customer_id, NULL, NULL FROM sales.customers"
    ),
}


def main(n: int) -> None:
    print(f"sqlglot {sqlglot.__version__},每类 {n} 次")
    print("| 查询 | 平均 ms | p50 ms | p95 ms | 仅解析平均 ms |")
    print("|---|---|---|---|---|")
    for name, sql in QUERIES.items():
        rewrite(sql, CATALOG, POLICY)  # 预热
        cost = []
        for _ in range(n):
            start = time.perf_counter()
            rewrite(sql, CATALOG, POLICY)
            cost.append((time.perf_counter() - start) * 1000)
        start = time.perf_counter()
        for _ in range(n):
            sqlglot.parse_one(sql, dialect="duckdb")
        parse_avg = (time.perf_counter() - start) * 1000 / n
        p95 = statistics.quantiles(cost, n=20)[18]
        print(f"| {name} | {statistics.mean(cost):.2f} | {statistics.median(cost):.2f} | {p95:.2f} | {parse_avg:.2f} |")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 1000)
