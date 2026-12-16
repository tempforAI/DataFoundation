"""V3-1 常驻内存:最小 FastAPI + DuckDB 服务的空闲 RSS 与 10 并发查询峰值 RSS。

两部分:
1. 分解:裸 Python → 导入 FastAPI/Uvicorn → 导入 DuckDB → 建实例 → 逐个 LOAD 扩展,每步 RSS。
2. 整服务:起 uvicorn 子进程,稳定后采样空闲 RSS;再按 trivial → agg_1m → agg_10m 依次
   打 ROUNDS 轮、每轮 10 个并发请求,外部采样服务进程 RSS 峰值。
   RSS 涨上去后一般不回落(分配器缓存),所以各阶段峰值是累积口径,按顺序读。
"""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import subprocess
import sys
import time

import httpx
import psutil

from common import HERE, RssSampler, ensure_extensions, machine_info, save_result, summarize

PORT = 58080
CONCURRENCY = 10
ROUNDS = 5

CONFIGS = {
    "默认(线程=逻辑核数,内存=物理内存80%)": {},
    "2线程,512MB(方案默认)": {"DF_THREADS": "2", "DF_MEMORY_LIMIT": "512MB"},
}

BREAKDOWN_SCRIPT = r"""
import json, os, psutil
p = psutil.Process()
out = {}
out["裸 Python"] = p.memory_info().rss
import fastapi, uvicorn
out["+ 导入 FastAPI/Uvicorn"] = p.memory_info().rss
import duckdb
out["+ 导入 DuckDB"] = p.memory_info().rss
from common import new_duck
con = new_duck(load=())
out["+ 建 DuckDB 实例"] = p.memory_info().rss
for ext in ("postgres", "mysql", "ducklake"):
    con.execute(f"LOAD {ext}")
    out[f"+ LOAD {ext}"] = p.memory_info().rss
print(json.dumps({k: round(v / 2**20, 1) for k, v in out.items()}, ensure_ascii=False))
"""


def breakdown() -> dict:
    p = subprocess.run([sys.executable, "-c", BREAKDOWN_SCRIPT], cwd=HERE,
                       capture_output=True, text=True, timeout=120, check=True)
    return json.loads(p.stdout.strip().splitlines()[-1])


async def fire(name: str) -> list[float]:
    """ROUNDS 轮,每轮 CONCURRENCY 个请求同时发出,返回每个请求的耗时。"""
    async def one(client: httpx.AsyncClient) -> float:
        t = time.perf_counter()
        r = await client.get(f"http://127.0.0.1:{PORT}/q/{name}")
        r.raise_for_status()
        return time.perf_counter() - t

    lat: list[float] = []
    async with httpx.AsyncClient(timeout=60) as client:
        for _ in range(ROUNDS):
            lat += await asyncio.gather(*[one(client) for _ in range(CONCURRENCY)])
    return lat


def wait_health(proc: subprocess.Popen, timeout: float = 30) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"服务启动即退出:{proc.stderr.read() if proc.stderr else ''}")
        try:
            if httpx.get(f"http://127.0.0.1:{PORT}/health", timeout=1).status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.2)
    raise TimeoutError("服务 30 秒内未就绪")


def run_service(env_extra: dict) -> dict:
    env = {**os.environ, **env_extra}
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app:app", "--port", str(PORT),
                             "--log-level", "warning"], cwd=HERE, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        wait_health(proc)
        time.sleep(5)  # 等启动期临时分配回落
        samples = []
        for _ in range(30):
            samples.append(psutil.Process(proc.pid).memory_info().rss / 2**20)
            time.sleep(0.1)
        out = {"idle_rss_mb": round(statistics.median(samples), 1), "stages": {}}
        for name in ("trivial", "agg_1m", "agg_10m"):
            with RssSampler(pid=proc.pid) as smp:
                lat = asyncio.run(fire(name))
            out["stages"][name] = {"peak_rss_mb": round(smp.peak / 2**20, 1), **summarize(lat)}
        time.sleep(3)
        out["rss_after_load_mb"] = round(psutil.Process(proc.pid).memory_info().rss / 2**20, 1)
        return out
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def main(tag: str) -> None:
    """tag 区分运行环境:service_memory = 宿主机;其它值(如 service_memory_linux_4c2g)用于限额容器里复跑。"""
    ensure_extensions()
    result = {"machine": machine_info(), "concurrency": CONCURRENCY, "rounds": ROUNDS,
              "breakdown_rss_mb": breakdown(), "service": {}}
    print(json.dumps(result["breakdown_rss_mb"], ensure_ascii=False))
    for cfg, env in CONFIGS.items():
        result["service"][cfg] = run_service(env)
        print(cfg, json.dumps(result["service"][cfg], ensure_ascii=False))
    save_result(tag, result)


if __name__ == "__main__":
    main(sys.argv[2] if sys.argv[1:2] == ["--tag"] else "service_memory")
