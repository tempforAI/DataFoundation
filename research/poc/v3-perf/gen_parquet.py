"""生成设备读数事实表 Parquet:100 万行与 1000 万行。

列:device_id(1000 台设备)、ts(2026 全年、按时间递增,模拟按时间追加写入)、value(指标值)、
status(ok 90% / warn 8% / error 2%)。按行号哈希确定性生成,重复执行数据一致。
"""

from __future__ import annotations

import sys
import time

from common import DATA, ensure_extensions, new_duck, rel

SIZES = {"1m": 1_000_000, "10m": 10_000_000}
N_DEVICES = 1000
YEAR_US = 365 * 86400 * 1_000_000


def parquet_path(size: str):
    return DATA / f"readings_{size}.parquet"


def generate(size: str) -> None:
    n = SIZES[size]
    DATA.mkdir(parents=True, exist_ok=True)
    out = parquet_path(size)
    con = new_duck(load=())
    con.execute("CREATE OR REPLACE MACRO hm(x, n) AS (hash(x) % n)::BIGINT")
    t = time.perf_counter()
    con.execute(f"""
        COPY (
            SELECT (1 + hm(i * 3, {N_DEVICES}))::INT AS device_id,
                   TIMESTAMP '2026-01-01' + to_microseconds((i * ({YEAR_US} / {n}))::BIGINT) AS ts,
                   hm(i * 7, 1000000) / 1000.0 AS value,
                   CASE WHEN hm(i * 13, 100) < 90 THEN 'ok'
                        WHEN hm(i * 13, 100) < 98 THEN 'warn' ELSE 'error' END AS status
            FROM range({n}) r(i)
            ORDER BY i
        ) TO '{out}' (FORMAT parquet)""")
    elapsed = time.perf_counter() - t
    rows = con.execute(f"SELECT count(*) FROM '{out}'").fetchone()[0]
    con.close()
    print(f"{rel(out)}: {rows} 行, {out.stat().st_size / 2**20:.1f} MB, 生成 {elapsed:.1f}s")


if __name__ == "__main__":
    ensure_extensions()
    for s in (sys.argv[1:] or list(SIZES)):
        generate(s)
