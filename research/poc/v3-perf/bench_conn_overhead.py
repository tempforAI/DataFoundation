"""V3-4 每查询新建 vs 复用:为「每租户隔离执行环境」提供开销数字。

延迟场景(每个跑 RUNS 次,单线程顺序执行):
  A 复用实例 + 复用连接           B 复用实例 + 每查询新游标
  C 每查询新建实例(不加载扩展)   D 每查询新建实例 + 加载三扩展 + 资源上限 + 安全锁定
  D2 对照:建实例时先设 2 线程再加载扩展(LOAD 耗时随线程数变化)
  E D + ATTACH 客户 PG 源(只读)+ 查一行     F 复用已 ATTACH 的实例 + 新游标查一行
  G D + ATTACH 租户 DuckLake(目录在 PG)+ 查一行  H 复用已 ATTACH DuckLake 的实例 + 新游标查一行
内存场景:同一进程里常驻 K 个「租户实例」(加载扩展 + ATTACH PG 源 + ATTACH DuckLake),看每个实例的 RSS 增量。

安全锁定 = 只放行该租户湖仓目录 + 关外部访问 + 锁配置,必须在 ATTACH 之后做(关了外部访问就不能再 ATTACH)。
"""

from __future__ import annotations

import gc
import shutil
import time

import duckdb
import psycopg

from common import (
    EXT_DIR,
    PG,
    WORK,
    ensure_extensions,
    machine_info,
    new_duck,
    pg_reader_dsn,
    rss_mb,
    save_result,
    summarize,
)

RUNS = 30
K_TENANTS = 20
LAKE_DB = "v3_lake"
LAKE_DATA = WORK / "lake_v3"
PG_ADMIN = dict(host=PG["host"], port=PG["port"], user=PG["admin_user"], password=PG["admin_password"])
LAKE_URI = (f"ducklake:postgres:host={PG['host']} port={PG['port']} dbname={LAKE_DB} "
            f"user={PG['admin_user']} password={PG['admin_password']}")

SIMPLE = "SELECT count(*) FROM range(1000)"
PG_POINT = "SELECT * FROM src.public.customers WHERE customer_id = 42"
LAKE_POINT = "SELECT count(*) FROM lake.main.small"


def prepare_lake() -> None:
    """建一个小 DuckLake 供 G/H 场景挂载(每次重建,保证可重复)。"""
    with psycopg.connect(dbname="postgres", autocommit=True, **PG_ADMIN) as c:
        c.execute(f"DROP DATABASE IF EXISTS {LAKE_DB} WITH (FORCE)")
        c.execute(f"CREATE DATABASE {LAKE_DB}")
    shutil.rmtree(LAKE_DATA, ignore_errors=True)
    LAKE_DATA.mkdir(parents=True)
    con = new_duck(load=("postgres", "ducklake"))
    con.execute(f"ATTACH '{LAKE_URI}' AS lake (DATA_PATH '{LAKE_DATA}/')")
    con.execute("CREATE TABLE lake.main.small AS SELECT range AS id FROM range(1000)")
    con.close()


def lockdown(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(f"SET allowed_directories = ['{LAKE_DATA}/']")
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")


def tenant_instance(attach_src: bool, attach_lake: bool) -> duckdb.DuckDBPyConnection:
    con = new_duck(threads=2, memory_limit="512MB", load=("postgres", "mysql", "ducklake"))
    if attach_src:
        con.execute(f"ATTACH '{pg_reader_dsn()}' AS src (TYPE postgres, READ_ONLY)")
    if attach_lake:
        con.execute(f"ATTACH '{LAKE_URI}' AS lake (DATA_PATH '{LAKE_DATA}/')")
    lockdown(con)
    return con


def timed(fn) -> dict:
    fn()  # 预热一次,不计入
    times = []
    for _ in range(RUNS):
        t = time.perf_counter()
        fn()
        times.append(time.perf_counter() - t)
    s = summarize(times)
    s["mean_ms"] = round(sum(times) / len(times) * 1000, 2)
    return s


def latency() -> dict:
    out = {}
    shared = new_duck(threads=2, memory_limit="512MB")
    out["A_复用实例_复用连接"] = timed(lambda: shared.execute(SIMPLE).fetchall())

    def b():
        cur = shared.cursor()
        cur.execute(SIMPLE).fetchall()
        cur.close()
    out["B_复用实例_每查询新游标"] = timed(b)

    def c():
        con = duckdb.connect()
        con.execute(SIMPLE).fetchall()
        con.close()
    out["C_每查询新建实例_不加载扩展"] = timed(c)

    def d():
        con = tenant_instance(False, False)
        con.execute(SIMPLE).fetchall()
        con.close()
    out["D_每查询新建实例_加载扩展_上限_锁定"] = timed(d)

    def d_slow():
        # 对照:建实例时先把线程降到 2 再 LOAD(常见写法),看顺序带来的差异
        con = duckdb.connect(config={"extension_directory": str(EXT_DIR), "threads": 2,
                                     "memory_limit": "512MB", "autoinstall_known_extensions": False,
                                     "autoload_known_extensions": False})
        for ext in ("postgres", "mysql", "ducklake"):
            con.execute(f"LOAD {ext}")
        con.execute(SIMPLE).fetchall()
        con.close()
    out["D2_对照_先设2线程再加载扩展"] = timed(d_slow)

    def e():
        con = tenant_instance(True, False)
        con.execute(PG_POINT).fetchall()
        con.close()
    out["E_每查询新建实例_ATTACH_PG源_查一行"] = timed(e)

    with_src = tenant_instance(True, False)

    def f():
        cur = with_src.cursor()
        cur.execute(PG_POINT).fetchall()
        cur.close()
    out["F_复用已ATTACH_PG源实例_新游标查一行"] = timed(f)

    def g():
        con = tenant_instance(False, True)
        con.execute(LAKE_POINT).fetchall()
        con.close()
    out["G_每查询新建实例_ATTACH_DuckLake_查一行"] = timed(g)

    with_lake = tenant_instance(False, True)

    def h():
        cur = with_lake.cursor()
        cur.execute(LAKE_POINT).fetchall()
        cur.close()
    out["H_复用已ATTACH_DuckLake实例_新游标查一行"] = timed(h)
    for con in (shared, with_src, with_lake):
        con.close()
    return out


def memory_per_tenant() -> dict:
    gc.collect()
    # 先建一个实例并跑查询,把扩展动态库与首次初始化的一次性开销排除在增量之外
    first = tenant_instance(True, True)
    first.execute(PG_POINT).fetchall()
    first.execute(LAKE_POINT).fetchall()
    base = rss_mb()
    tenants = []
    for _ in range(K_TENANTS):
        con = tenant_instance(True, True)
        con.execute(PG_POINT).fetchall()
        con.execute(LAKE_POINT).fetchall()
        tenants.append(con)
    time.sleep(1)
    after = rss_mb()
    for con in tenants + [first]:
        con.close()
    return {"k": K_TENANTS, "rss_before_mb": round(base, 1), "rss_after_mb": round(after, 1),
            "per_tenant_instance_mb": round((after - base) / K_TENANTS, 1)}


def main() -> None:
    ensure_extensions()
    prepare_lake()
    result = {"machine": machine_info(), "runs": RUNS, "latency": latency(), "memory": memory_per_tenant()}
    for k, v in result["latency"].items():
        print(k, v)
    print(result["memory"])
    save_result("conn_overhead", result)


if __name__ == "__main__":
    main()
