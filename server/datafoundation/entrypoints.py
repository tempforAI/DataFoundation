"""进程入口 `df-server`、`df-worker`(14 §2.2;14-01 一个镜像三个入口,`df-admin` 归 P1-19)。

两者都先走 `startup.boot`(14 §3.6、16 §4.3),通过后:
- `df-server`:在同一个事件循环里起 uvicorn(端口 8700,14 §2.2),访问日志由我们的中间件写,
  uvicorn 自己的访问日志与 `Server` 头关闭;转发头只按 `DF_TRUST_PROXY` 在中间件里取。
- `df-worker`:清空 `tmp/worker/`(08 §2.5、15 T-27),之后进任务运行时 `jobs.runtime.Runtime`
  (认领执行、每 30 秒心跳行与心跳文件、维护排程,08 §8.6、14 §8.1、§8.4)。
- `df-server` 在档 1 且 `DF_JOBS_EMBEDDED=true` 时,同一事件循环里起内嵌执行器(08 §2.7)。

退出码:正常 0;配置与启动校验 1;分离自检 78(16 §4.3【假设 A10】)。
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import signal
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

import datafoundation
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role
from datafoundation.logs import setup_logging
from datafoundation.startup import EXIT_CONFIG, Booted, Readiness, StartupFailed, boot
from datafoundation.store import StoreError

if TYPE_CHECKING:
    from datafoundation.gateway.service import QueryService

HTTP_PORT = 8700  # 14 §2.2:容器内端口固定,宿主端口由 DF_HTTP_PORT 映射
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
    from datafoundation.bridge.paired_sso import PairedSso, PairedSsoError, load_paired_sso
    from datafoundation.bridge.runtime import BridgeRuntime
    from datafoundation.engine.factory import EngineUnavailable
    from datafoundation.gateway.assembly import (
        QueryAssembly,
        container_memory_mib,
        create_query_assembly,
    )
    from datafoundation.gateway.result_cleanup import cleanup_expired_results
    from datafoundation.operational_metrics import publish_metrics
    from datafoundation.startup import EXTENSION_DIR

    booted = await boot(env, Role.SERVER)
    logging.getLogger().setLevel(booted.settings.log_level)
    paired: PairedSso | None = None
    stop = asyncio.Event()
    embedded: asyncio.Task[None] | None = None
    bridge: BridgeRuntime | None = None
    bridge_task: asyncio.Task[None] | None = None
    result_cleanup: asyncio.Task[None] | None = None
    metrics_task: asyncio.Task[None] | None = None
    queries: QueryAssembly | None = None
    try:
        try:
            paired = await load_paired_sso(booted.db, booted.settings)
        except (PairedSsoError, StoreError):
            raise StartupFailed(EXIT_CONFIG, ["paired_sso_invalid"]) from None
        readiness = Readiness(
            booted.settings, booted.db, Role.SERVER, Path(booted.settings.data_dir)
        )
        try:
            queries = create_query_assembly(
                booted.settings,
                booted.db,
                EXTENSION_DIR,
                container_limit_mib=container_memory_mib(),
                reserve_api_projection=True,
                # Runtime reserves another real 512 MiB only in single mode
                # with measured cgroup capacity and remaining file cache budget.
                reserve_federated=True,
            )
        except EngineUnavailable:
            raise StartupFailed(EXIT_CONFIG, ["query_engine_budget_unavailable"]) from None
        app = create_app(
            booted.settings,
            booted.db,
            readiness,
            sso=paired.flow if paired is not None else None,
            query_service=queries.service,
        )
        # Actual bounded assembly capability, not a user-supplied boolean.
        app.state.query_assembly = queries
        from datafoundation.ai.runtime import available_gateway, catalog_available

        app.state.ai_gateway = available_gateway(booted.db, booted.settings)

        async def catalog_ready() -> bool:
            return await catalog_available(booted.db, booted.settings)

        app.state.ai_catalog_available = catalog_ready
        config = uvicorn.Config(
            app,
            host="0.0.0.0",  # noqa: S104 — 容器内监听,宿主端口映射由编排决定(14 §2.2)
            port=port,
            log_config=None,
            access_log=False,
            server_header=False,
            proxy_headers=False,
        )
        embedded = start_embedded(booted, stop, queries.service)
        server = uvicorn.Server(config)
        bridge = BridgeRuntime(booted.db, booted.settings, app, paired)
        if booted.settings.tier == 1:
            from datafoundation.connect.master_sync.admission import FileAdmissionReader
            from datafoundation.connect.master_sync.coordinator import MasterSyncCoordinator
            from datafoundation.connect.master_sync.runtime import (
                master_available,
                master_cron_available,
            )
            from datafoundation.connect.master_sync.target import target_factory

            admission = FileAdmissionReader(Path(booted.settings.data_dir))
            app.state.master_sync_coordinator = MasterSyncCoordinator(
                booted.db,
                target_factory(bridge.master_target),
                admission,
                admission=admission,
                min_interval=int(booted.settings.values["DF_SCHEDULE_MIN_INTERVAL_SECONDS"]),
            )

            async def master_ready() -> bool:
                return await master_available(booted.db, booted.settings)

            async def master_cron_ready() -> bool:
                return await master_cron_available(booted.db, booted.settings)

            app.state.master_sync_available = master_ready
            app.state.master_sync_cron_available = master_cron_ready
        if paired is not None:
            bridge.include_verified_protocol(paired)
        bridge_task = asyncio.create_task(bridge.run(stop, lambda: server.started))
        result_cleanup = asyncio.create_task(cleanup_expired_results(booted.db, stop))
        metrics_task = asyncio.create_task(
            publish_metrics(
                booted.db, booted.settings, Path(booted.settings.data_dir), stop, readiness
            )
        )
        await server.serve()
    finally:
        stop.set()
        if result_cleanup is not None:
            await asyncio.gather(result_cleanup, return_exceptions=True)
        if metrics_task is not None:
            await asyncio.gather(metrics_task, return_exceptions=True)
        if embedded is not None:
            await asyncio.gather(embedded, return_exceptions=True)
        try:
            if bridge_task is not None:
                await asyncio.gather(bridge_task, return_exceptions=True)
            if bridge is not None:
                await bridge.aclose()
            elif paired is not None:
                await paired.aclose()
        finally:
            if queries is not None:
                if not await asyncio.to_thread(queries.close):
                    log.error("query_engine_shutdown_incomplete")
            await booted.db.close()


def start_embedded(
    booted: Booted, stop: asyncio.Event, shared: QueryService | None = None
) -> asyncio.Task[None] | None:
    """档 1 且 `DF_JOBS_EMBEDDED=true`:在 df-server 进程里起内嵌执行器。

    依据 08 §2.7;档 2、3 开内嵌执行器由配置校验拒绝(14 §3.6 第 4 条)。
    """
    if not booted.settings.jobs_embedded:
        return None
    from datafoundation.ai.runtime import mark_catalog
    from datafoundation.engine.factory import EngineUnavailable
    from datafoundation.gateway.exports.runtime import register_embedded_export_runtime
    from datafoundation.jobs.runtime import Runtime, build_registry, new_worker_id

    registry = build_registry(booted.settings, db=booted.db, embedded_exports=shared is not None)
    worker_id = new_worker_id()
    if shared is not None:
        try:
            worker_id = register_embedded_export_runtime(registry, booted.settings, shared)
        except EngineUnavailable:
            raise StartupFailed(EXIT_CONFIG, ["embedded_export_unavailable"]) from None
    worker_id = mark_catalog(worker_id, registry)
    runtime = Runtime(
        booted.db,
        booted.settings,
        SYSTEM_CLOCK,
        role="embedded",
        registry=registry,
        worker_id=worker_id,
    )
    task = asyncio.create_task(runtime.run(stop), name="jobs-embedded")
    task.add_done_callback(_embedded_done)
    return task


def _embedded_done(task: asyncio.Task[None]) -> None:
    if not task.cancelled() and task.exception() is not None:
        log.error("jobs.embedded_crashed", exc_info=task.exception())


def server_main(argv: Sequence[str] | None = None) -> int:
    del argv
    setup_logging("server", datafoundation.__version__)
    try:
        asyncio.run(run_server(os.environ))
    except StartupFailed as exc:
        return _report(exc)
    return 0


# ------------------------------------------------------------------ df-worker


def clear_worker_tmp(data_root: Path) -> None:
    """进程启动时清空后台落盘目录(08 §2.5):上次异常退出留下的中间文件不能被下一个任务看到。"""
    tmp = data_root / "tmp" / "worker"
    for child in tmp.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


async def run_worker(booted: Booted, stop: asyncio.Event) -> None:
    """`df-worker` 主循环:任务运行时(认领全部种类、心跳行、维护排程,08 §8.6、14 §8.1)。"""
    from datafoundation.ai.runtime import mark_catalog
    from datafoundation.connect.master_sync.runtime import (
        MasterCronWorker,
        register_shared_cron_worker,
        register_shared_master_worker,
    )
    from datafoundation.engine.factory import EngineUnavailable
    from datafoundation.gateway.assembly import container_memory_mib
    from datafoundation.gateway.exports.runtime import register_shared_export_worker
    from datafoundation.jobs.runtime import Runtime, build_registry, new_worker_id
    from datafoundation.startup import EXTENSION_DIR

    registry = build_registry(booted.settings, db=booted.db)
    worker_id: str | None = None
    master_cron: MasterCronWorker | None = None
    if booted.settings.tier == 1:
        try:
            # The fifth marker is emitted only with the actual combined budget,
            # schedule handler and mandatory repair hook. Never reuse a partial
            # registration after an unavailable capability.
            master_cron = register_shared_cron_worker(
                registry, booted.db, booted.settings, EXTENSION_DIR
            )
            worker_id = master_cron.worker_id
        except EngineUnavailable:
            registry = build_registry(booted.settings, db=booted.db)
            try:
                worker_id = register_shared_master_worker(
                    registry, booted.db, booted.settings, EXTENSION_DIR
                )
            except EngineUnavailable:
                registry = build_registry(booted.settings, db=booted.db)
                try:
                    worker_id = register_shared_export_worker(
                        registry,
                        booted.settings,
                        EXTENSION_DIR,
                        container_limit_mib=container_memory_mib(),
                    )
                except EngineUnavailable:
                    raise StartupFailed(EXIT_CONFIG, ["worker_engine_budget_unavailable"]) from None
                worker_id = mark_catalog(worker_id, registry)
    else:
        worker_id = mark_catalog(new_worker_id(), registry)
    runtime = Runtime(
        booted.db,
        booted.settings,
        SYSTEM_CLOCK,
        role="worker",
        alive_file=HEARTBEAT_FILE,
        registry=registry,
        worker_id=worker_id,
        master_cron=master_cron,
    )
    from datafoundation.operational_metrics import publish_metrics

    metrics_task = asyncio.create_task(
        publish_metrics(booted.db, booted.settings, Path(booted.settings.data_dir), stop)
    )
    try:
        await runtime.run(stop)
    finally:
        stop.set()
        await asyncio.gather(metrics_task, return_exceptions=True)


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
