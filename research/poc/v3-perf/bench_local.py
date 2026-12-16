"""V3-2 本地分析性能:设备读数 Parquet 上的常见聚合,测耗时 p50/p95、峰值内存、是否溢出。

每个(数据量, 配置, 查询)组合在独立子进程里跑,避免前一个查询的内存缓存污染下一个的峰值。
每组:1 次冷跑(单列)+ RUNS 次计时 + 1 次开剖析取 DuckDB 自报的峰值缓冲内存与溢出量。
耗时口径 = 执行 + 把结果全部取回 Python(fetchall)。
"""

from __future__ import annotations

import json
import subprocess
import sys
import time

import duckdb

from common import TMP, RssSampler, machine_info, new_duck, rel, save_result, summarize
from gen_parquet import parquet_path

RUNS = 20

# 标准查询 Q1-Q4 对应「常见聚合」,计入 p95 ≤ 3 秒目标;S1-S3 是压力查询,用来看内存上限下是否溢出或报错。
QUERIES = {
    "Q1_按天按设备汇总": """
        SELECT device_id, ts::DATE AS day, sum(value) AS s, avg(value) AS a, count(*) AS c
        FROM readings GROUP BY 1, 2 ORDER BY 2, 1 LIMIT 10000""",
    "Q2_按月Top10设备": """
        SELECT month, device_id, total FROM (
            SELECT date_trunc('month', ts) AS month, device_id, sum(value) AS total
            FROM readings GROUP BY 1, 2)
        QUALIFY row_number() OVER (PARTITION BY month ORDER BY total DESC) <= 10
        ORDER BY month, total DESC""",
    "Q3_带过滤按天汇总": """
        SELECT ts::DATE AS day, status, count(*) AS c, avg(value) AS a, max(value) AS mx
        FROM readings
        WHERE ts >= TIMESTAMP '2026-03-01' AND ts < TIMESTAMP '2026-04-01'
          AND device_id BETWEEN 100 AND 199 AND status <> 'ok'
        GROUP BY 1, 2 ORDER BY 1, 2""",
    "Q4_按天按状态计数": """
        SELECT ts::DATE AS day, status, count(*) AS c FROM readings GROUP BY 1, 2 ORDER BY 1, 2""",
    "S1_压力_按设备按小时分组": """
        SELECT count(*) AS groups, sum(a) AS chk FROM (
            SELECT device_id, date_trunc('hour', ts) AS h, avg(value) AS a FROM readings GROUP BY 1, 2)""",
    "S2_压力_按设备窗口差值": """
        SELECT count(*) AS n, avg(d) AS avg_delta FROM (
            SELECT value - lag(value) OVER (PARTITION BY device_id ORDER BY ts) AS d FROM readings)""",
    "S3_压力_全表排序编号": """
        SELECT count(*) AS n, sum(rn) AS chk FROM (
            SELECT row_number() OVER (ORDER BY value, ts) AS rn FROM readings)""",
}

CONFIGS = {
    "默认(线程=逻辑核数,内存=物理内存80%)": dict(threads=None, memory_limit=None),
    "4线程,内存默认(模拟4核)": dict(threads=4, memory_limit=None),
    "2线程,512MB(方案默认)": dict(threads=2, memory_limit="512MB"),
}


def worker(size: str, cfg_name: str, qname: str) -> dict:
    cfg = CONFIGS[cfg_name]
    tmp = TMP / f"local_{size}_c{list(CONFIGS).index(cfg_name)}_q{list(QUERIES).index(qname)}"
    con = new_duck(load=(), temp_dir=tmp, **cfg)
    con.execute(f"CREATE VIEW readings AS SELECT * FROM read_parquet('{parquet_path(size)}')")
    sql = QUERIES[qname]
    out: dict = {"size": size, "config": cfg_name, "query": qname}
    try:
        with RssSampler(watch_dir=tmp) as smp:
            t = time.perf_counter()
            rows = con.execute(sql).fetchall()
            out["cold_s"] = round(time.perf_counter() - t, 4)
            out["result_rows"] = len(rows)
            times = []
            for _ in range(RUNS):
                t = time.perf_counter()
                con.execute(sql).fetchall()
                times.append(time.perf_counter() - t)
            con.execute("PRAGMA enable_profiling='no_output'")
            con.execute(sql).fetchall()
            prof = json.loads(con.get_profiling_information())["system"]
            con.execute("PRAGMA disable_profiling")
        out.update(summarize(times))
        out["peak_rss_mb"] = round(smp.peak / 2**20, 1)
        out["peak_tmpdir_mb_sampled"] = round(smp.peak_dir_bytes / 2**20, 1)
        out["duckdb_peak_buffer_mb"] = round(prof["peak_buffer_memory"] / 2**20, 1)
        out["duckdb_peak_temp_dir_mb"] = round(prof["peak_temp_dir_size"] / 2**20, 1)
        out["duckdb_bytes_spilled_mb"] = round(prof["total_bytes_spilled"] / 2**20, 1)
        out["error"] = None
    except duckdb.Error as e:  # 内存不足等:记录原样错误,这正是要观察的结果
        out["error"] = f"{type(e).__name__}: {str(e).splitlines()[0]}"
    con.close()
    return out


def main(sizes: list[str], tag: str) -> None:
    """tag 区分运行环境:local = 宿主机;其它值(如 linux_4c)用于在限额容器里复跑,结果另存。"""
    results = []
    for size in sizes:
        if not parquet_path(size).exists():
            raise FileNotFoundError(f"缺少 {rel(parquet_path(size))},先跑 gen_parquet.py")
        for cfg_name in CONFIGS:
            for qname in QUERIES:
                p = subprocess.run([sys.executable, __file__, "--worker", size, cfg_name, qname],
                                   capture_output=True, text=True, timeout=1800)
                if p.returncode != 0:
                    # 子进程被杀(容器内超内存时被 OOM 杀,返回码 -9)也是要观察的结果,记下来不中断整轮
                    r = {"size": size, "config": cfg_name, "query": qname,
                         "error": f"子进程异常退出 returncode={p.returncode}: {p.stderr.strip()[-300:]}"}
                else:
                    r = json.loads(p.stdout.strip().splitlines()[-1])
                results.append(r)
                print(json.dumps(r, ensure_ascii=False))
    save_result(tag, {"machine": machine_info(with_extensions=False), "runs_per_case": RUNS, "results": results})


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        print(json.dumps(worker(*sys.argv[2:5]), ensure_ascii=False))
    else:
        args = sys.argv[1:]
        tag = "local"
        if args[:1] == ["--tag"]:
            tag, args = args[1], args[2:]
        main(args or ["1m", "10m"], tag)
