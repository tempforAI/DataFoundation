"""V3-3 联邦查询:DuckDB 以只读账号 ATTACH READ_ONLY 客户的 MySQL 与 PostgreSQL,测
ATTACH 耗时、带过滤明细、分组聚合、跨源关联的耗时与内存,并判断过滤/整句是否下推。

下推判断两路证据:
- 源端日志(权威):PG 对 df_reader 开了 log_statement=all,读容器日志;MySQL 开 general_log 写表。
- DuckDB EXPLAIN:看扫描算子里是否带过滤条件 / 是否整句下推。
每组配置在独立子进程里跑;「整句下推」开关只对新 ATTACH 的库生效,所以开/关各起一个子进程。
"""

from __future__ import annotations

import json
import subprocess
import sys
import time

import duckdb
import pymysql

from common import (
    MY,
    RssSampler,
    ensure_extensions,
    machine_info,
    my_reader_dsn,
    new_duck,
    pg_reader_dsn,
    save_result,
    summarize,
)

RUNS = 10

QUERIES = {
    "F1_PG明细_索引列过滤": "SELECT * FROM pg.public.payments WHERE order_id BETWEEN 500000 AND 500099",
    "F2_PG明细_时间与非索引列过滤": """
        SELECT payment_id, paid_amount FROM pg.public.payments
        WHERE channel = 'card' AND paid_at >= TIMESTAMP '2026-06-01' AND paid_at < TIMESTAMP '2026-06-02'""",
    "F3_MySQL明细_索引列过滤": "SELECT * FROM my.shop.orders WHERE customer_id = 4242",
    "F4_MySQL明细_时间与非索引列过滤": """
        SELECT order_id, amount, status FROM my.shop.orders
        WHERE created_at >= TIMESTAMP '2026-06-01' AND created_at < TIMESTAMP '2026-06-02' AND status = 'refund'""",
    "F5_MySQL明细_LIMIT": "SELECT * FROM my.shop.orders LIMIT 100",
    "F6_PG分组聚合_全表": "SELECT channel, count(*), sum(paid_amount) FROM pg.public.payments GROUP BY channel",
    "F7_MySQL分组聚合_全表": "SELECT status, count(*), sum(amount) FROM my.shop.orders GROUP BY status",
    "F8_跨源关联_一个月": """
        SELECT p.channel, o.status, count(*) AS c, sum(p.paid_amount) AS s
        FROM my.shop.orders o JOIN pg.public.payments p ON p.order_id = o.order_id
        WHERE o.created_at >= TIMESTAMP '2026-06-01' AND o.created_at < TIMESTAMP '2026-07-01'
        GROUP BY 1, 2""",
    "F9_跨源关联_全量": """
        SELECT p.channel, o.status, count(*) AS c, sum(p.paid_amount) AS s
        FROM my.shop.orders o JOIN pg.public.payments p ON p.order_id = o.order_id
        GROUP BY 1, 2""",
    # 对照:把聚合整句交给源库(网关可选的直通路径)
    "F10_PG聚合_postgres_query直通": """
        SELECT * FROM postgres_query('pg',
            'SELECT channel, count(*), sum(paid_amount) FROM public.payments GROUP BY channel')""",
    "F11_MySQL聚合_mysql_query直通": """
        SELECT * FROM mysql_query('my',
            'SELECT status, count(*), sum(amount) FROM shop.orders GROUP BY status')""",
}

CONFIGS = {
    "4线程,内存默认,整句下推开(扩展默认)": dict(threads=4, memory_limit=None, remote=True),
    "4线程,内存默认,整句下推关": dict(threads=4, memory_limit=None, remote=False),
    "2线程,512MB,整句下推开(扩展默认)": dict(threads=2, memory_limit="512MB", remote=True),
}


def _is_fetch(stmt: str) -> bool:
    """只留取数语句:去掉会话设置、事务控制、连接健康检查、目录元数据查询等噪声。
    MySQL 扩展走预处理语句(general_log 里是 Execute),PG 扩展走 COPY ... TO STDOUT。"""
    u = stmt.upper()
    if u.strip().rstrip(";") in ("SELECT 1", "SELECT PG_EXPORT_SNAPSHOT()"):
        return False
    if "INFORMATION_SCHEMA" in u or "PG_CATALOG" in u:
        return False
    return "SELECT" in u or "COPY" in u


class SourceLog:
    """抓一条查询在源库实际收到的语句。"""

    def __init__(self) -> None:
        self.my = pymysql.connect(host=MY["host"], port=MY["port"], user=MY["admin_user"],
                                  password=MY["admin_password"], autocommit=True)
        with self.my.cursor() as c:
            c.execute("SET GLOBAL log_output = 'TABLE'")
            c.execute("SET GLOBAL general_log = 'ON'")

    def mark(self) -> int:
        with self.my.cursor() as c:
            c.execute("TRUNCATE TABLE mysql.general_log")
        return len(self._pg_lines())

    @staticmethod
    def _pg_lines() -> list[str]:
        p = subprocess.run(["docker", "logs", "dfpoc-pg"], capture_output=True, text=True, timeout=30, check=True)
        return (p.stdout + p.stderr).splitlines()

    def collect(self, pg_mark: int) -> dict:
        pg = [ln.split("statement: ", 1)[1] for ln in self._pg_lines()[pg_mark:] if "statement: " in ln]
        with self.my.cursor() as c:
            c.execute("SELECT CONVERT(argument USING utf8mb4) FROM mysql.general_log "
                      "WHERE user_host LIKE 'df_reader%%' AND command_type IN ('Query', 'Execute')")
            my = [r[0] for r in c.fetchall()]
        return {"pg": sorted({s[:400] for s in pg if _is_fetch(s)}),
                "mysql": sorted({s[:400] for s in my if _is_fetch(s)})}

    def close(self) -> None:
        with self.my.cursor() as c:
            c.execute("SET GLOBAL general_log = 'OFF'")
        self.my.close()


def worker(cfg_name: str) -> dict:
    cfg = CONFIGS[cfg_name]
    con = new_duck(threads=cfg["threads"], memory_limit=cfg["memory_limit"], load=("postgres", "mysql"))
    if not cfg["remote"]:
        con.execute("SET pg_enable_remote_pushdown = false")
        con.execute("SET mysql_enable_remote_pushdown = false")
    out: dict = {"config": cfg_name}
    t = time.perf_counter()
    con.execute(f"ATTACH '{pg_reader_dsn()}' AS pg (TYPE postgres, READ_ONLY)")
    out["attach_pg_s"] = round(time.perf_counter() - t, 4)
    t = time.perf_counter()
    con.execute(f"ATTACH '{my_reader_dsn()}' AS my (TYPE mysql, READ_ONLY)")
    out["attach_mysql_s"] = round(time.perf_counter() - t, 4)

    log = SourceLog()
    out["queries"] = {}
    for qname, sql in QUERIES.items():
        r: dict = {}
        try:
            r["explain"] = "\n".join(row[1] for row in con.execute("EXPLAIN " + sql).fetchall())
            mark = log.mark()
            with RssSampler() as smp:
                t = time.perf_counter()
                rows = con.execute(sql).fetchall()
                r["cold_s"] = round(time.perf_counter() - t, 4)
                r["source_statements"] = log.collect(mark)
                times = []
                for _ in range(RUNS):
                    t = time.perf_counter()
                    con.execute(sql).fetchall()
                    times.append(time.perf_counter() - t)
            r.update(summarize(times))
            r["result_rows"] = len(rows)
            r["peak_rss_mb"] = round(smp.peak / 2**20, 1)
            r["error"] = None
        except duckdb.Error as e:
            r["error"] = f"{type(e).__name__}: {str(e).splitlines()[0]}"
        out["queries"][qname] = r
    log.close()
    con.close()
    return out


def main() -> None:
    ensure_extensions()
    results = []
    for cfg_name in CONFIGS:
        p = subprocess.run([sys.executable, __file__, "--worker", cfg_name],
                           capture_output=True, text=True, timeout=3600)
        if p.returncode != 0:
            raise RuntimeError(f"子进程失败 {cfg_name}:\n{p.stderr}")
        r = json.loads(p.stdout.strip().splitlines()[-1])
        results.append(r)
        brief = {q: (v.get("p50_s"), v.get("p95_s"), v.get("peak_rss_mb"), v.get("error"))
                 for q, v in r["queries"].items()}
        print(cfg_name, r["attach_pg_s"], r["attach_mysql_s"], json.dumps(brief, ensure_ascii=False))
    save_result("federation", {"machine": machine_info(), "runs_per_query": RUNS, "results": results})


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        print(json.dumps(worker(sys.argv[2]), ensure_ascii=False))
    else:
        main()
