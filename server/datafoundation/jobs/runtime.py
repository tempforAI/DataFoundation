"""任务运行时:把执行器、维护排程、心跳行装配进 `df-worker` 主循环与档 1 内嵌执行器(08 §2.7;14 §8.1、
§8.4)。

- `df-worker`(`role="worker"`):认领全部登记过的种类,并发 `DF_WORKER_CONCURRENCY`;每 30 秒写
  `df_worker_heartbeats`(`role='worker'`)并触碰容器存活文件(14 §8.1)。
- `df-server` 内嵌执行器(`role="embedded"`,只在 `DF_JOBS_EMBEDDED=true` 时起,档 1):只认领 08 §2.7
  那一行,并发 1;心跳行 `role='embedded'`——`/readyz` 与 `/me` 判断「有没有 worker」只看
  `role='worker'`,内嵌执行器不会让页面误以为部署了 worker(上传仍返回 409 `worker_required`,06 §6)。
- 杂务循环(每 30 秒):心跳行;每小时给缺少「下一次」的租户补排维护任务(08 §2.2);到点执行平台维护。
  杂务里的元数据库错误只记日志,下一拍再试,不拖垮进程。

各业务包的处理函数在 `build_registry` 里登记(本包只登记维护任务;后续包在这里追加一行)。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import secrets
import socket
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import datafoundation
from datafoundation.actions.backend import ProductionBackend
from datafoundation.actions.runs import Actions
from datafoundation.ai.catalog_service import register_catalog
from datafoundation.ai.runtime import available_gateway
from datafoundation.clock import Clock
from datafoundation.config import Role, Settings
from datafoundation.connect.discovery import register_discovery
from datafoundation.connect.files.task import register as register_file_ingest
from datafoundation.jobs import maintenance
from datafoundation.jobs.executor import Executor
from datafoundation.jobs.registry import Registry
from datafoundation.startup import EXTENSION_DIR
from datafoundation.store import Database, StoreError

if TYPE_CHECKING:
    from datafoundation.connect.master_sync.runtime import MasterCronWorker

log = logging.getLogger(__name__)

HOUSEKEEPING_SECONDS = 30.0  # 14 §8.1 心跳间隔
PLATFORM_RETRY = timedelta(hours=1)  # 平台维护失败后隔多久再试


def new_worker_id() -> str:
    """主机名:进程号:随机串(05 §2.2,同 df_jobs.locked_by;主机名用于重启后放回遗留任务,08 §8.8)。"""
    return f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(4)}"


def build_registry(
    settings: Settings, *, db: Database | None = None, embedded_exports: bool = False
) -> Registry:
    registry = Registry()
    maintenance.register(
        registry,
        access_log_retention_days=int(settings.access_log_retention_days),
        export_root=Path(settings.data_dir)
        if db is not None
        and settings.tier == 1
        and (settings.role is Role.WORKER or (settings.role is Role.SERVER and embedded_exports))
        else None,
    )
    register_discovery(registry, settings)
    if settings.tier == 1:
        register_file_ingest(registry, Path(settings.data_dir), EXTENSION_DIR)
    if db is not None:
        Actions(
            db,
            settings.master_key,
            ProductionBackend(db, settings),
            previous=settings.master_key_previous,
        ).register(registry)
        register_catalog(registry, available_gateway(db, settings))
    return registry


class Runtime:
    """一个进程里的任务运行时。"""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        clock: Clock,
        *,
        role: str,
        registry: Registry | None = None,
        worker_id: str | None = None,
        alive_file: Path | None = None,
        housekeeping_seconds: float = HOUSEKEEPING_SECONDS,
        claim_interval: float | None = None,
        master_cron: MasterCronWorker | None = None,
    ) -> None:
        self.db = db
        self.clock = clock
        self.role = role
        self.worker_id = worker_id or new_worker_id()
        marker = self.worker_id.split(":")[-1] == "master-cron-v1"
        registered_tick = registry is not None and registry.get("master_sync_schedule") is not None
        if marker or registered_tick or master_cron is not None:
            from datafoundation.connect.master_sync.cron import TICK_KIND
            from datafoundation.connect.master_sync.runtime import CRON_PATTERN

            if (
                not marker
                or master_cron is None
                or re.fullmatch(CRON_PATTERN, self.worker_id) is None
                or role != "worker"
                or settings.role is not Role.WORKER
                or settings.tier != 1
                or registry is None
                or registry is not master_cron.registry
                or self.worker_id != master_cron.worker_id
                or registry.get(TICK_KIND) is None
                or master_cron.repair.db is not db
            ):
                raise ValueError("cron worker registration incomplete")
        self.master_cron = master_cron
        self.alive_file = alive_file
        self.housekeeping_seconds = housekeeping_seconds
        self.executor = Executor(
            db,
            registry if registry is not None else build_registry(settings, db=db),
            clock,
            worker_id=self.worker_id,
            role=role,
            concurrency=int(settings.worker_concurrency or 1),
            tenant_limit=settings.tenant_max_running_jobs,
            **({"claim_interval": claim_interval} if claim_interval is not None else {}),
        )
        self.platform = maintenance.PlatformMaintenance(
            db,
            settings.db_admin_url,
            clock,
            access_log_retention_days=int(settings.access_log_retention_days),
        )
        self._refill_at: datetime | None = None
        self._started_at: datetime | None = None

    async def run(self, stop: asyncio.Event) -> None:
        async with self.db.platform() as tx:
            # 启动时刻取库时钟,避免各主机时钟漂移(P1-03 决策 14)。
            self._started_at = await tx.fetchval("SELECT clock_timestamp()")
        await self.executor.recover()
        # 首次认领前发布进程心跳,同机新执行器才能识别本进程仍存活的任务。
        await self._beat()
        log.info("jobs.runtime_started", extra={"worker_id": self.worker_id, "role": self.role})
        chores = asyncio.create_task(self._housekeeping(stop))
        try:
            await self.executor.run(stop)
        finally:
            stop.set()
            await chores
            await self._remove_beat()
            log.info("jobs.runtime_stopped", extra={"worker_id": self.worker_id})

    async def _housekeeping(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await self.chores()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), self.housekeeping_seconds)

    async def chores(self) -> None:
        """一拍杂务:心跳、补排、平台维护。各自兜住元数据库错误。"""
        try:
            await self._beat()
        except StoreError:
            log.warning("worker.heartbeat_failed")
        if self.master_cron is not None:
            from datafoundation.connect.master_sync.mapping import MappingError

            try:
                async with asyncio.timeout(5):
                    await self.master_cron.repair.batch()
            except (TimeoutError, StoreError, MappingError):
                # Repair is retried by the next bounded housekeeping pass.
                log.warning("jobs.master_cron_repair_failed")
        now = self.clock.now()
        if self._refill_at is None or now >= self._refill_at:
            try:
                created = await maintenance.ensure_periodic(self.db, self.clock)
                self._refill_at = now + maintenance.REFILL_INTERVAL
                if created:
                    log.info("jobs.periodic_scheduled", extra={"created": created})
            except StoreError:
                log.warning("jobs.periodic_schedule_failed")
        try:
            await self.platform.tick()
        except StoreError:
            log.exception("jobs.platform_maintenance_failed")
            self.platform.next_at = now + PLATFORM_RETRY

    async def _beat(self) -> None:
        async with self.db.platform() as tx:
            await tx.execute(
                """INSERT INTO df.df_worker_heartbeats
                     (worker_id, host, role, version, started_at, beat_at, running_jobs)
                   VALUES ($1, $2, $3, $4, coalesce($5, clock_timestamp()), clock_timestamp(), $6)
                   ON CONFLICT (worker_id) DO UPDATE
                     SET beat_at = clock_timestamp(), running_jobs = EXCLUDED.running_jobs""",
                self.worker_id,
                self.executor.host,
                self.role,
                datafoundation.__version__,
                self._started_at,
                self.executor.running_jobs,
            )
        if self.alive_file is not None:
            self.alive_file.touch()

    async def _remove_beat(self) -> None:
        with contextlib.suppress(StoreError):
            async with self.db.platform() as tx:
                await tx.execute(
                    "DELETE FROM df.df_worker_heartbeats WHERE worker_id = $1", self.worker_id
                )
