"""V3 关键结论固化。

两类用例:
- 读 results/*.json:把本次实测数字对应的结论写成断言(数字由 bench_*.py 产生)。
- 现场复验(标 live):直接连测试容器复验行为结论,需要先按 README 起容器并跑 setup_sources.py。
"""

from __future__ import annotations

import duckdb
import psycopg
import pymysql
import pytest

from bench_federation import SourceLog
from common import MY, MY_SRC_DB, PG, PG_SRC_DB, load_result, my_reader_dsn, new_duck, pg_reader_dsn

PLAN_CFG = "2线程,512MB(方案默认)"
P95_TARGET_S = 3.0


def _local(tag: str) -> list[dict]:
    return load_result(tag)["results"]


@pytest.mark.parametrize("tag", ["local", "local_linux_4c2g"])
def test_standard_queries_on_10m_meet_p95_target_under_plan_limits(tag):
    """方案默认 2 线程 / 512MB 下,千万行常见聚合 Q1-Q4 全部成功且 p95 ≤ 3 秒(本机实测口径)。"""
    rows = [r for r in _local(tag) if r["size"] == "10m" and r["config"] == PLAN_CFG and r["query"].startswith("Q")]
    assert len(rows) == 4
    for r in rows:
        assert r["error"] is None, r
        assert r["p95_s"] <= P95_TARGET_S, r


@pytest.mark.parametrize("tag", ["local", "local_linux_4c2g"])
def test_stress_queries_spill_instead_of_failing_under_512mb(tag):
    """512MB 上限下压力查询不报错;全表排序会溢出到磁盘并正常完成(溢出路径可用)。"""
    rows = {r["query"]: r for r in _local(tag) if r["size"] == "10m" and r["config"] == PLAN_CFG}
    for name, r in rows.items():
        assert r["error"] is None, (name, r)
    assert rows["S3_压力_全表排序编号"]["duckdb_bytes_spilled_mb"] > 0


def test_process_rss_can_exceed_memory_limit():
    """memory_limit 只约束 DuckDB 缓冲区,进程 RSS 会超过它:容器内存预算不能等于 memory_limit。"""
    rows = [r for r in _local("local") if r["size"] == "10m" and r["config"] == PLAN_CFG]
    assert max(r["peak_rss_mb"] for r in rows) > 512
    assert all(r["duckdb_peak_buffer_mb"] <= 512 for r in rows)


@pytest.mark.parametrize("tag", ["service_memory", "service_memory_linux_4c2g"])
def test_service_idle_and_concurrent_peak_rss(tag):
    """最小服务(三扩展已加载)空闲 RSS < 200MB;方案上限下 10 并发千万行聚合峰值 < 1GB。"""
    svc = load_result(tag)["service"]
    for cfg in svc.values():
        assert cfg["idle_rss_mb"] < 200, cfg
    assert svc[PLAN_CFG]["stages"]["agg_10m"]["peak_rss_mb"] < 1024


def test_memory_limit_and_threads_are_instance_global():
    """memory_limit / threads 是实例级:同实例的游标共享,不同实例互不影响。
    所以「每租户独立资源上限」只能靠每租户独立实例实现。"""
    a = new_duck(load=())
    cur = a.cursor()
    cur.execute("SET memory_limit='256MiB'")
    cur.execute("SET threads=1")
    assert a.execute("SELECT current_setting('memory_limit')").fetchone()[0] == "256.0 MiB"
    assert a.execute("SELECT current_setting('threads')").fetchone()[0] == 1
    b = new_duck(load=())
    assert b.execute("SELECT current_setting('memory_limit')").fetchone()[0] != "256.0 MiB"
    with pytest.raises(duckdb.Error):
        a.execute("SET SESSION memory_limit='128MB'")
    for c in (cur, a, b):
        c.close()


def test_running_query_can_be_interrupted_for_timeout():
    """DuckDB 没有语句级超时设置;网关超时要靠另一线程对该连接调用 interrupt(),查询应在毫秒级内中止。"""
    import threading
    import time

    con = new_duck(threads=2, memory_limit="512MB", load=())
    timer = threading.Timer(0.2, con.interrupt)
    timer.start()
    t = time.perf_counter()
    with pytest.raises(duckdb.InterruptException):
        # 100 亿行组合的交叉计数,规模足以保证不被打断时远超 1 秒
        con.execute("SELECT count(*) FROM range(200000) a, range(50000) b WHERE (a.range + b.range) % 7 = 3").fetchall()
    assert time.perf_counter() - t < 1.0
    timer.cancel()
    assert con.execute("SELECT 1").fetchone() == (1,)  # 中断后连接仍可用
    con.close()


def test_new_instance_is_far_slower_than_reuse():
    """每查询新建实例(含扩展加载)比复用实例慢两个数量级以上:租户实例必须缓存复用。"""
    lat = load_result("conn_overhead")["latency"]
    reuse = lat["B_复用实例_每查询新游标"]["p50_s"]
    fresh = lat["D_每查询新建实例_加载扩展_上限_锁定"]["p50_s"]
    assert fresh >= 100 * max(reuse, 1e-4)
    assert lat["D2_对照_先设2线程再加载扩展"]["p50_s"] > fresh
    assert load_result("conn_overhead")["memory"]["per_tenant_instance_mb"] < 20


def test_cross_source_join_reads_pg_side_without_filter():
    """跨源关联:MySQL 侧带上了时间过滤,PG 侧只做了列裁剪、整表读取(关联条件不会下推到另一源)。"""
    for r in load_result("federation")["results"]:
        q = r["queries"]["F8_跨源关联_一个月"]
        assert any("created_at" in s for s in q["source_statements"]["mysql"])
        assert q["source_statements"]["pg"], "PG 侧应有取数语句"
        assert all("order_id" not in s.split("WHERE", 1)[-1] for s in q["source_statements"]["pg"])


# ---------- 现场复验:需要测试容器 ----------

@pytest.fixture
def fed():
    con = new_duck(threads=2, memory_limit="512MB", load=("postgres", "mysql"))
    con.execute(f"ATTACH '{pg_reader_dsn()}' AS pg (TYPE postgres, READ_ONLY)")
    con.execute(f"ATTACH '{my_reader_dsn()}' AS my (TYPE mysql, READ_ONLY)")
    log = SourceLog()
    yield con, log
    log.close()
    con.close()


@pytest.mark.live
def test_live_filter_and_aggregate_pushed_down_to_both_sources(fed):
    con, log = fed
    mark = log.mark()
    assert con.execute("SELECT count(*) FROM pg.public.payments WHERE order_id BETWEEN 10 AND 19").fetchone()[0] == 10
    assert con.execute("SELECT count(*) FROM my.shop.orders WHERE order_id BETWEEN 10 AND 19").fetchone()[0] == 10
    got = log.collect(mark)
    assert any("count(*)" in s and "BETWEEN 10 AND 19" in s for s in got["pg"]), got
    assert any("count(*)" in s and "BETWEEN 10 AND 19" in s for s in got["mysql"]), got


@pytest.mark.live
def test_live_read_only_attach_blocks_writes_even_with_privileged_account():
    """READ_ONLY 挂载即使用有写权限的管理员账号也写不进去。拦截层不同:PG 全由 DuckDB 拦;
    MySQL 的 INSERT 由 DuckDB 拦,UPDATE/DELETE 是发到 MySQL 后被扩展开的只读事务拒绝。"""
    my_admin = pymysql.connect(host=MY["host"], port=MY["port"], user=MY["admin_user"],
                               password=MY["admin_password"], database=MY_SRC_DB, autocommit=True)
    pg_admin = psycopg.connect(host=PG["host"], port=PG["port"], user=PG["admin_user"],
                               password=PG["admin_password"], dbname=PG_SRC_DB, autocommit=True)
    with my_admin.cursor() as c:
        c.execute("DROP TABLE IF EXISTS ro_probe")
        c.execute("CREATE TABLE ro_probe (id INT PRIMARY KEY)")
        c.execute("INSERT INTO ro_probe VALUES (1), (2), (3)")
    pg_admin.execute("DROP TABLE IF EXISTS ro_probe")
    pg_admin.execute("CREATE TABLE ro_probe (id INT PRIMARY KEY)")
    pg_admin.execute("INSERT INTO ro_probe VALUES (1), (2), (3)")
    con = new_duck(load=("postgres", "mysql"))
    con.execute(f"ATTACH 'host={MY['host']} port={MY['port']} database={MY_SRC_DB} user={MY['admin_user']} "
                f"password={MY['admin_password']}' AS my (TYPE mysql, READ_ONLY)")
    con.execute(f"ATTACH 'host={PG['host']} port={PG['port']} dbname={PG_SRC_DB} user={PG['admin_user']} "
                f"password={PG['admin_password']}' AS pg (TYPE postgres, READ_ONLY)")
    try:
        for t in (f"my.{MY_SRC_DB}.ro_probe", "pg.public.ro_probe"):
            for sql in (f"INSERT INTO {t} VALUES (4)", f"UPDATE {t} SET id = 10 WHERE id = 2",
                        f"DELETE FROM {t} WHERE id = 1"):
                with pytest.raises(duckdb.Error):
                    con.execute(sql)
        with my_admin.cursor() as c:
            c.execute("SELECT id FROM ro_probe ORDER BY id")
            assert [r[0] for r in c.fetchall()] == [1, 2, 3]
        assert [r[0] for r in pg_admin.execute("SELECT id FROM ro_probe ORDER BY id").fetchall()] == [1, 2, 3]
    finally:
        con.close()
        with my_admin.cursor() as c:
            c.execute("DROP TABLE IF EXISTS ro_probe")
        pg_admin.execute("DROP TABLE IF EXISTS ro_probe")
        my_admin.close()
        pg_admin.close()
