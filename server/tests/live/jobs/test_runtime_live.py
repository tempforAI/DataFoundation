"""df-worker 主循环与档 1 内嵌执行器在真元数据库上跑起来(08 §2.7、§8.6;14 §8.1、§8.4)。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from uuid import UUID

import pytest

from datafoundation.config import Role
from datafoundation.entrypoints import start_embedded
from datafoundation.jobs.runtime import Runtime
from datafoundation.startup import Booted
from datafoundation.store import Database
from tests.live.jobs.support import db_clock, put, row, settings_for
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_tenant

pytestmark = pytest.mark.live


async def _wait_status(db: Database, tenant: UUID, job_id: UUID, status: str) -> None:
    for _ in range(100):
        if (await row(db, tenant, job_id))["status"] == status:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"任务没有变成 {status}")


async def _beats(db: Database) -> list[tuple[str, str]]:
    async with db.platform() as tx:
        rows = await tx.fetch("SELECT worker_id, role FROM df.df_worker_heartbeats")
    return [(r["worker_id"], r["role"]) for r in rows]


@pytest.mark.req("14:14-21")
def test_worker_runtime_runs_jobs_beats_and_schedules_maintenance(
    migrated_db: MetaDb, tmp_path: Path
) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        job = await put(db, tenant, "retention_cleanup", key="runtime:once")
        alive = tmp_path / "alive"
        runtime = Runtime(
            db,
            settings_for(migrated_db),
            await db_clock(db),
            role="worker",
            worker_id="host-r:1:beef",
            alive_file=alive,
            claim_interval=0.05,
        )
        stop = asyncio.Event()
        task = asyncio.create_task(runtime.run(stop))
        await _wait_status(db, tenant, job, "done")
        assert ("host-r:1:beef", "worker") in await _beats(db)
        assert alive.exists()  # 容器存活探针看的文件(14 §8.1)
        async with db.in_tenant(tenant) as tx:
            kinds = {
                r["kind"]
                for r in await tx.fetch("SELECT kind FROM df.df_jobs WHERE status = 'pending'")
            }
        assert kinds == {"audit_anchor", "audit_verify", "retention_cleanup"}
        stop.set()
        await asyncio.wait_for(task, 10)
        assert await _beats(db) == []  # 正常退出删自己的心跳行

    run(with_db(migrated_db, body))


@pytest.mark.req("08:S-10")
@pytest.mark.req("14:14-21")
def test_embedded_executor_claims_only_embedded_kinds_and_beats_as_embedded(
    migrated_db: MetaDb,
) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        upload = await put(db, tenant, "file_ingest", key="embedded:file")
        cleanup = await put(db, tenant, "retention_cleanup", key="embedded:cleanup")
        settings = settings_for(migrated_db, Role.SERVER, DF_JOBS_EMBEDDED="true")
        booted = cast(Booted, SimpleNamespace(settings=settings, db=db))
        stop = asyncio.Event()
        task = start_embedded(booted, stop)
        assert task is not None
        await _wait_status(db, tenant, cleanup, "done")
        assert [b for _, b in await _beats(db)] == ["embedded"]
        stop.set()
        await asyncio.wait_for(task, 40)
        # 上传解析不在 08 §2.7 那一行:内嵌执行器不认领,仍等 df-worker(06 §6 的 409 由 P1-12 做)
        assert (await row(db, tenant, upload))["status"] == "pending"

    run(with_db(migrated_db, body))


def test_embedded_executor_is_off_unless_configured(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        settings = settings_for(migrated_db, Role.SERVER)
        booted = cast(Booted, SimpleNamespace(settings=settings, db=db))
        assert start_embedded(booted, asyncio.Event()) is None

    run(with_db(migrated_db, body))
