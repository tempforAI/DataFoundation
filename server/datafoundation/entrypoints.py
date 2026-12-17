"""进程入口 `df-server`、`df-worker`(14 §2.2;14-01 一个镜像三个入口,`df-admin` 归 P1-19)。

两者都先走 `startup.boot`(14 §3.6、16 §4.3),通过后:
- `df-server`:在同一个事件循环里起 uvicorn(端口 8700,14 §2.2),访问日志由我们的中间件写,
  uvicorn 自己的访问日志与 `Server` 头关闭;转发头只按 `DF_TRUST_PROXY` 在中间件里取。
- `df-worker`:清空 `tmp/worker/`(08 §2.5、15 T-27),每 30 秒写心跳行与心跳文件(14 §8.1)。
  认领与执行任务归调度包 P1-05,接在 `run_worker` 的循环里。

退出码:正常 0;配置与启动校验 1;分离自检 78(16 §4.3【假设 A10】)。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import shutil
import signal
import socket
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path

import datafoundation
from datafoundation.config import Role
from datafoundation.logs import setup_logging
from datafoundation.startup import Booted, Readiness, StartupFailed, boot
from datafoundation.store import Database, DatabaseUnavailable

HTTP_PORT = 8700  # 14 §2.2:容器内端口固定,宿主端口由 DF_HTTP_PORT 映射
HEARTBEAT_SECONDS = 30  # 14 §8.1
HEARTBEAT_FILE = Path("/tmp/df-worker.alive")  # noqa: S108 — 14 §8.1 规定的容器内心跳文件

log = logging.getLogger("datafoundation.entrypoints")


def _report(exc: StartupFailed) -> int:
    for line in exc.lines:
        print(line, file=sys.stderr)
        log.error(line)
    return exc.exit_code


# ------------------------------------------------------------------ df-server


async def run_server(env: Mapping[str, str], *, port: int = HTTP_PORT) -> None:
    import uvicorn

    from datafoundation.api.app import create_app

    booted = await boot(env, Role.SERVER)
    logging.getLogger().setLevel(booted.settings.log_level)
    readiness = Readiness(booted.settings, booted.db, Role.SERVER, Path(booted.settings.data_dir))
    app = create_app(booted.settings, booted.db, readiness)
    config = uvicorn.Config(
        app,
        host="0.0.0.0",  # noqa: S104 — 容器内监听,宿主端口映射由编排决定(14 §2.2)
        port=port,
        log_config=None,
        access_log=False,
        server_header=False,
        proxy_headers=False,
    )
    try:
        await uvicorn.Server(config).serve()
    finally:
        await booted.db.close()


def server_main(argv: Sequence[str] | None = None) -> int:
    del argv
    setup_logging("server", datafoundation.__version__)
    try:
        asyncio.run(run_server(os.environ))
    except StartupFailed as exc:
        return _report(exc)
    return 0


# ------------------------------------------------------------------ df-worker


def worker_id() -> str:
    """主机名:进程号:随机串(05 §2.2,同 df_jobs.locked_by)。"""
    return f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(4)}"


def clear_worker_tmp(data_root: Path) -> None:
    """进程启动时清空后台落盘目录(08 §2.5):上次异常退出留下的中间文件不能被下一个任务看到。"""
    tmp = data_root / "tmp" / "worker"
    for child in tmp.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


async def beat(db: Database, wid: str, started_at: datetime, running_jobs: int = 0) -> None:
    async with db.platform() as tx:
        await tx.execute(
            """INSERT INTO df.df_worker_heartbeats
                 (worker_id, host, role, version, started_at, beat_at, running_jobs)
               VALUES ($1, $2, 'worker', $3, $4, clock_timestamp(), $5)
               ON CONFLICT (worker_id) DO UPDATE
                 SET beat_at = clock_timestamp(), running_jobs = EXCLUDED.running_jobs""",
            wid,
            socket.gethostname(),
            datafoundation.__version__,
            started_at,
            running_jobs,
        )
    HEARTBEAT_FILE.touch()


async def remove_beat(db: Database, wid: str) -> None:
    with contextlib.suppress(DatabaseUnavailable):
        async with db.platform() as tx:
            await tx.execute("DELETE FROM df.df_worker_heartbeats WHERE worker_id = $1", wid)


async def run_worker(booted: Booted, stop: asyncio.Event) -> None:
    wid = worker_id()
    # 启动时刻取库时钟,避免各主机时钟漂移(产品代码不直接读系统时钟,架构守卫 system-clock)。
    async with booted.db.platform() as tx:
        started_at = await tx.fetchval("SELECT clock_timestamp()")
    log.info("worker.started", extra={"worker_id": wid})
    try:
        while not stop.is_set():
            try:
                await beat(booted.db, wid, started_at)
            except DatabaseUnavailable:
                log.warning("worker.heartbeat_failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), HEARTBEAT_SECONDS)
    finally:
        await remove_beat(booted.db, wid)
        log.info("worker.stopped", extra={"worker_id": wid})


async def _worker(env: Mapping[str, str]) -> None:
    booted = await boot(env, Role.WORKER)
    logging.getLogger().setLevel(booted.settings.log_level)
    clear_worker_tmp(Path(booted.settings.data_dir))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    try:
        await run_worker(booted, stop)
    finally:
        await booted.db.close()


def worker_main(argv: Sequence[str] | None = None) -> int:
    del argv
    setup_logging("worker", datafoundation.__version__)
    try:
        asyncio.run(_worker(os.environ))
    except StartupFailed as exc:
        return _report(exc)
    return 0
