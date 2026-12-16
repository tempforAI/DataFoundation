"""资源上限探针:在独立子进程里跑一条重查询,输出一行 JSON(状态、耗时、CPU/墙钟比、峰值常驻内存、进程是否仍可用)。

放在子进程里跑,是为了让「超限」只影响这个进程,并能单独量到它的峰值内存与 CPU 时间。
用法:
    python resource_probe.py memory <memory_limit> <temp_directory 或 ''>
    python resource_probe.py threads <threads>
"""

import json
import resource
import sys
import time

import duckdb

# 6000 万个不同分组键的哈希聚合:不限内存时实测峰值常驻约 2 GB(见 RESULT.md),足以冲破 256 MiB 上限。
MEMORY_QUERY = "SELECT count(*) FROM (SELECT i, count(*) FROM range(60000000) t(i) GROUP BY i)"
# range() 是单线程数据源,测并行度必须先物化成表再扫。
THREADS_QUERY = "SELECT sum(hash(i * 31 + 7) % 1000003) FROM t"


def _peak_rss_mb() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024  # macOS 单位字节,Linux 单位 KB


def _cpu_seconds() -> float:
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return usage.ru_utime + usage.ru_stime


def probe_memory(memory_limit: str, temp_directory: str) -> dict:
    con = duckdb.connect(config={"memory_limit": memory_limit, "threads": "2", "temp_directory": temp_directory})
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")
    start = time.perf_counter()
    try:
        con.execute(MEMORY_QUERY).fetchall()
        status, error = "ok", ""
    except duckdb.Error as e:
        status, error = type(e).__name__, str(e).splitlines()[0]
    wall = time.perf_counter() - start
    alive = con.execute("SELECT 42").fetchall() == [(42,)]
    return {"status": status, "error": error, "wall_s": round(wall, 2),
            "peak_rss_mb": round(_peak_rss_mb()), "alive": alive}


def probe_threads(threads: int) -> dict:
    con = duckdb.connect(config={"memory_limit": "2GiB", "temp_directory": ""})
    con.execute("CREATE TABLE t AS SELECT i FROM range(30000000) r(i)")
    con.execute(f"SET threads = {threads}")
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")
    con.execute(THREADS_QUERY).fetchall()  # 预热
    cpu0, start = _cpu_seconds(), time.perf_counter()
    for _ in range(3):
        con.execute(THREADS_QUERY).fetchall()
    wall = time.perf_counter() - start
    return {"threads": threads, "wall_s": round(wall, 2),
            "cpu_over_wall": round((_cpu_seconds() - cpu0) / wall, 2)}


if __name__ == "__main__":
    kind = sys.argv[1]
    if kind == "memory":
        result = probe_memory(sys.argv[2], sys.argv[3])
    elif kind == "threads":
        result = probe_threads(int(sys.argv[2]))
    else:
        raise SystemExit(f"未知探针类型:{kind}")
    print(json.dumps(result, ensure_ascii=False))
