"""jobs 集成用例共用的小工具(只在 tests/live/jobs 里用)。"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from uuid import UUID

from datafoundation.config import Role, Settings, load_settings
from datafoundation.jobs import queue
from datafoundation.store import Database, Row
from tests.support.clock import FrozenClock
from tests.support.env import base_env
from tests.support.metadb import MetaDb


def settings_for(meta: MetaDb, role: Role = Role.WORKER, **overrides: str) -> Settings:
    return load_settings(
        base_env(db_url=meta.app_dsn, admin_url=meta.owner_dsn, **overrides), role
    )


async def db_now(db: Database) -> datetime:
    async with db.platform() as tx:
        value: datetime = await tx.fetchval("SELECT clock_timestamp()")
    return value


async def db_clock(db: Database) -> FrozenClock:
    return FrozenClock(await db_now(db))


async def put(
    db: Database, tenant: UUID, kind: str = "retention_cleanup", key: str | None = None, **kw: Any
) -> UUID:
    async with db.in_tenant(tenant) as tx:
        job_id = await queue.enqueue(
            tx,
            tenant_id=tenant,
            kind=kind,
            idempotency_key=key or f"test:{kind}:{tenant}:{json.dumps(kw, default=str)}",
            **kw,
        )
    assert job_id is not None
    return job_id


async def row(db: Database, tenant: UUID, job_id: UUID) -> Row:
    async with db.in_tenant(tenant) as tx:
        found = await tx.fetchrow(
            """SELECT *, extract(epoch FROM run_at - clock_timestamp()) AS due_in
                 FROM df.df_jobs WHERE id = $1""",
            job_id,
        )
    assert found is not None
    return found


async def make_due(db: Database, tenant: UUID, job_id: UUID) -> None:
    """把退避后的任务提前到现在(代替等 1、5、30 分钟)。"""
    async with db.in_tenant(tenant) as tx:
        await tx.execute(
            "UPDATE df.df_jobs SET run_at = clock_timestamp() WHERE id = $1", job_id
        )


async def expire_lease(db: Database, tenant: UUID, job_id: UUID) -> None:
    """模拟心跳停止 2 分钟:租约到期。"""
    async with db.in_tenant(tenant) as tx:
        await tx.execute(
            """UPDATE df.df_jobs SET locked_until = clock_timestamp() - interval '1 second'
                WHERE id = $1""",
            job_id,
        )
