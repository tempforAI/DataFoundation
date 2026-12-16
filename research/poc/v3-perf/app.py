"""V3-1 被测对象:最小 FastAPI + 进程内 DuckDB 服务。

启动即建一个 DuckDB 实例并加载 postgres / mysql / ducklake 扩展(与 df-server 常驻形态一致);
每个请求从该实例开一个游标执行预置查询。同步路由由 FastAPI 放进线程池执行,
所以 10 个并发请求会真实地并发落到 DuckDB 上。

资源上限由环境变量传入:DF_THREADS、DF_MEMORY_LIMIT(不设 = DuckDB 默认)。
"""

from __future__ import annotations

import os

from fastapi import FastAPI, HTTPException

from common import new_duck
from gen_parquet import parquet_path

_threads = os.environ.get("DF_THREADS")
db = new_duck(threads=int(_threads) if _threads else None,
              memory_limit=os.environ.get("DF_MEMORY_LIMIT") or None)

QUERIES = {
    "trivial": "SELECT 42",
    "agg_1m": f"""SELECT status, count(*), avg(value) FROM read_parquet('{parquet_path("1m")}')
                  GROUP BY 1 ORDER BY 1""",
    "agg_10m": f"""SELECT device_id, ts::DATE AS day, sum(value), count(*)
                   FROM read_parquet('{parquet_path("10m")}') GROUP BY 1, 2 ORDER BY 2, 1 LIMIT 1000""",
}

app = FastAPI()


@app.get("/health")
def health() -> dict:
    return {"ok": True}


@app.get("/q/{name}")
def query(name: str) -> dict:
    sql = QUERIES.get(name)
    if sql is None:
        raise HTTPException(404, f"未知查询 {name}")
    cur = db.cursor()
    try:
        rows = cur.execute(sql).fetchall()
    finally:
        cur.close()
    return {"rows": len(rows)}
