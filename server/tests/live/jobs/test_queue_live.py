"""任务队列在真 Postgres 上的行为:幂等、去重、认领、租约、重试、崩溃(08 §8.5–§8.8)。

08:S-30–S-35 的正式验收在期二 P2-05(17 §7.7 跨期拆分第 3 条);这里是期一的集成用例。
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest

from datafoundation.jobs import queue
from datafoundation.jobs.errors import JobFailed
from datafoundation.jobs.executor import Executor
from datafoundation.jobs.queue import Job, SecretInPayload
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.store import Database, migrate
from datafoundation.tenancy.provision import suspend_tenant
from tests.live.jobs.support import db_clock, expire_lease, make_due, put, row
from tests.support.clock import FrozenClock
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import APP_VERSION, with_db
from tests.support.tenants import new_tenant

pytestmark = pytest.mark.live

KINDS = ["retention_cleanup", "audit_verify", "file_ingest"]


def executor(db: Database, registry: Registry, wid: str = "host-a:1:aaaa", **kw: Any) -> Executor:
    params: dict[str, Any] = {"role": "worker", "concurrency": 2, "tenant_limit": 2} | kw
    return Executor(db, registry, FrozenClock(), worker_id=wid, **params)


@pytest.mark.req("08:S-34")
def test_same_idempotency_key_twice_has_no_effect_and_dedupe_merges(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        async with db.in_tenant(tenant) as tx:
            first = await queue.enqueue(
                tx, tenant_id=tenant, kind="model_run", idempotency_key="model:m1:t0"
            )
            again = await queue.enqueue(
                tx, tenant_id=tenant, kind="model_run", idempotency_key="model:m1:t0"
            )
            # 上游多次变化:去重键相同的待执行任务只留一条,run_at = 现在 + 去抖(08 §8.4)
            d1 = await queue.enqueue(
                tx,
                tenant_id=tenant,
                kind="model_run",
                idempotency_key="model:m2:snap1",
                dedupe_key="model:m2",
                delay=timedelta(seconds=60),
            )
            d2 = await queue.enqueue(
                tx,
                tenant_id=tenant,
                kind="model_run",
                idempotency_key="model:m2:snap2",
                dedupe_key="model:m2",
                delay=timedelta(seconds=60),
            )
            count = await tx.fetchval("SELECT count(*) FROM df.df_jobs")
        assert first is not None and again is None
        assert d1 is not None and d2 is None
        assert count == 2
        merged = await row(db, tenant, d1)
        assert 55 <= float(merged["due_in"]) <= 60
        # 第一条开始运行后,同一去重键可以再排一条(部分唯一索引只管 pending)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """UPDATE df.df_jobs SET status = 'running', locked_by = 'h:1:a',
                          locked_until = clock_timestamp() + interval '2 minutes' WHERE id = $1""",
                d1,
            )
            d3 = await queue.enqueue(
                tx,
                tenant_id=tenant,
                kind="model_run",
                idempotency_key="model:m2:snap3",
                dedupe_key="model:m2",
            )
        assert d3 is not None

    run(with_db(migrated_db, body))


@pytest.mark.req("08:S-34")
def test_enqueue_commits_and_rolls_back_with_the_business_write(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> int:
        tenant = await new_tenant(db)
        with pytest.raises(RuntimeError):
            async with db.in_tenant(tenant) as tx:
                await queue.enqueue(
                    tx, tenant_id=tenant, kind="source_health", idempotency_key="health:s:1"
                )
                raise RuntimeError("业务写入失败")
        async with db.in_tenant(tenant) as tx:
            return int(await tx.fetchval("SELECT count(*) FROM df.df_jobs"))

    assert run(with_db(migrated_db, body)) == 0


@pytest.mark.req("08:S-31")
def test_two_processes_claiming_concurrently_never_share_a_job(migrated_db: MetaDb) -> None:
    async def body() -> None:
        a = await Database.open(migrated_db.app_secret, max_size=8, application_name="df-a")
        b = await Database.open(migrated_db.app_secret, max_size=8, application_name="df-b")
        try:
            tenants = [await new_tenant(a) for _ in range(6)]
            for i in range(30):
                await put(a, tenants[i % 6], key=f"t:{i}")
            claims = [queue.claim(a, KINDS, 100, "host-a:1:a") for _ in range(20)]
            claims += [queue.claim(b, KINDS, 100, "host-b:1:b") for _ in range(20)]
            got = [j for j in await asyncio.gather(*claims) if j is not None]
        finally:
            await a.close()
            await b.close()
        ids = [j.id for j in got]
        assert len(ids) == 30 and len(set(ids)) == 30
        assert {j.locked_by for j in got} == {"host-a:1:a", "host-b:1:b"}

    run(body())


@pytest.mark.req("08:S-31")
def test_suspended_tenant_jobs_and_tenant_running_limit(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        busy, other, paused = [await new_tenant(db) for _ in range(3)]
        for i in range(4):
            await put(db, busy, key=f"busy:{i}")
        await put(db, other, key="other:0")
        await put(db, paused, key="paused:0")
        await suspend_tenant(db, paused, "operator", await db_clock(db))
        got = []
        while (job := await queue.claim(db, KINDS, 2, "host-a:1:a")) is not None:
            got.append(job)
        by_tenant = {t: sum(1 for j in got if j.tenant_id == t) for t in (busy, other, paused)}
        assert by_tenant == {busy: 2, other: 1, paused: 0}

    run(with_db(migrated_db, body))


@pytest.mark.req("08:S-32")
def test_expired_lease_is_reclaimed_and_late_owner_cannot_write(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        job_id = await put(db, tenant)
        mine = await queue.claim(db, KINDS, 2, "host-a:1:a")
        assert mine is not None and mine.attempts == 1
        assert await queue.heartbeat(db, mine)
        assert await queue.claim(db, KINDS, 2, "host-b:1:b") is None  # 租约有效时不被重领
        await expire_lease(db, tenant, job_id)
        theirs = await queue.claim(db, KINDS, 2, "host-b:1:b")
        assert theirs is not None and theirs.id == job_id and theirs.attempts == 2
        # 迟到的原执行者:心跳与写回都更新到 0 行
        assert not await queue.heartbeat(db, mine)
        async with db.in_tenant(tenant) as tx:
            assert not await queue.finish(tx, mine, "done", result={"by": "a"})
            assert await queue.finish(tx, theirs, "done", result={"by": "b"})
        final = await row(db, tenant, job_id)
        assert final["status"] == "done" and final["result"] == '{"by": "b"}'
        assert final["finished_at"] is not None and final["locked_until"] is None

    run(with_db(migrated_db, body))


@pytest.mark.req("08:S-33")
def test_retry_backoff_then_failed_on_the_fourth_failure(migrated_db: MetaDb) -> None:
    async def failing(ctx: JobContext) -> None:
        raise RuntimeError("对方暂时不可用")

    registry = Registry()
    registry.register("retention_cleanup", failing)

    async def body(db: Database) -> list[tuple[str, int, float]]:
        tenant = await new_tenant(db)
        job_id = await put(db, tenant)
        seen = []
        for _ in range(4):
            await executor(db, registry).run_until_idle()
            r = await row(db, tenant, job_id)
            seen.append((str(r["status"]), int(r["attempts"]), float(r["due_in"])))
            assert "对方暂时不可用" in str(r["last_error"])
            await make_due(db, tenant, job_id)
        return seen

    seen = run(with_db(migrated_db, body))
    assert [(s, a) for s, a, _ in seen] == [
        ("pending", 1),
        ("pending", 2),
        ("pending", 3),
        ("failed", 4),
    ]
    for (_, _, due), minutes in zip(seen[:3], (1, 5, 30), strict=True):
        assert minutes * 60 - 5 <= due <= minutes * 60


@pytest.mark.req("08:S-33")
def test_repeatedly_crashed_job_is_failed_once_past_the_limit(migrated_db: MetaDb) -> None:
    ran: list[int] = []

    async def handler(ctx: JobContext) -> None:
        ran.append(ctx.job.attempts)

    registry = Registry()
    registry.register("retention_cleanup", handler)

    async def body(db: Database) -> Mapping[str, Any]:
        tenant = await new_tenant(db)
        job_id = await put(db, tenant)
        # 执行者每次都在执行中崩溃:认领后租约过期,被下一个进程重领(attempts 每次 + 1)
        for i in range(4):
            crashed = await queue.claim(db, KINDS, 2, f"host-{i}:1:x")
            assert crashed is not None and crashed.attempts == i + 1
            await expire_lease(db, tenant, job_id)
        await executor(db, registry).run_until_idle()
        return await row(db, tenant, job_id)

    final = run(with_db(migrated_db, body))
    assert ran == []
    assert (final["status"], final["attempts"]) == ("failed", 5)
    assert final["last_error"] == queue.EXHAUSTED_MESSAGE


@pytest.mark.req("08:S-32")
def test_restart_releases_this_hosts_running_jobs_without_resetting_attempts(
    migrated_db: MetaDb,
) -> None:
    async def body(db: Database) -> tuple[Mapping[str, Any], Mapping[str, Any], int]:
        tenant = await new_tenant(db)
        here = await put(db, tenant, key="here")
        there = await put(db, tenant, key="there")
        assert await queue.claim(db, KINDS, 5, "host-a:11:old") is not None
        assert await queue.claim(db, KINDS, 5, "host-b:12:old") is not None
        released = await executor(db, Registry(), wid="host-a:99:new").recover()
        return await row(db, tenant, here), await row(db, tenant, there), released

    here, there, released = run(with_db(migrated_db, body))
    assert released == 1
    assert (here["status"], here["attempts"], here["locked_by"]) == ("pending", 1, "")
    assert (there["status"], there["locked_by"]) == ("running", "host-b:12:old")


def test_cancel_pending_and_running_jobs(migrated_db: MetaDb) -> None:
    started = asyncio.Event()

    async def slow(ctx: JobContext) -> None:
        started.set()
        await asyncio.sleep(10)

    registry = Registry()
    registry.register("retention_cleanup", slow)

    async def body(db: Database) -> tuple[Any, ...]:
        tenant = await new_tenant(db)
        target = await new_tenant(db)  # 只借一个 UUID 当定义编号
        queued = await put(db, tenant, kind="audit_verify", key="q", target_id=target)
        running = await put(db, tenant, key="r")
        ex = executor(db, registry, heartbeat_interval=0.05)
        task = asyncio.create_task(ex.run_until_idle())
        await started.wait()
        async with db.in_tenant(tenant) as tx:
            n = await queue.cancel_for_target(tx, target)
            ok = await queue.cancel(tx, running)
            again = await queue.cancel(tx, running)
        await asyncio.wait_for(task, 5)  # 心跳发现已取消 → 协作中止
        return n, ok, again, await row(db, tenant, queued), await row(db, tenant, running)

    n, ok, again, queued, running = run(with_db(migrated_db, body))
    assert (n, ok, again) == (1, True, False)
    assert queued["status"] == "canceled" and running["status"] == "canceled"
    assert running["result"] is None  # 被取消的执行者没有写回


# 不标 security:闸门 L5 只跑不依赖容器的安全用例,本条随 L2 的集成用例跑;
# 同一要点的单元用例(tests/jobs/test_queue_unit.py)标了 security。
@pytest.mark.req("08:S-35")
def test_no_password_or_token_reaches_payload_or_last_error(migrated_db: MetaDb) -> None:
    password = "hunter" + "2"
    conn = "postgresql://u:" + password + "@10.0.0.5:5432/erp"

    async def leaky(ctx: JobContext) -> None:
        raise JobFailed(f"连接失败:{conn}")

    registry = Registry()
    registry.register("retention_cleanup", leaky)

    async def body(db: Database) -> list[str]:
        tenant = await new_tenant(db)
        with pytest.raises(SecretInPayload):
            await put(db, tenant, key="bad", payload={"dsn": conn})
        with pytest.raises(SecretInPayload):
            await put(db, tenant, key="bad2", payload={"source": {"password": password}})
        await put(db, tenant, key="ok", payload={"source_id": str(tenant)})
        await executor(db, registry).run_until_idle()
        async with db.in_tenant(tenant) as tx:
            rows = await tx.fetch("SELECT payload::text AS p, last_error, status FROM df.df_jobs")
        assert [r["status"] for r in rows] == ["failed"]
        return [str(r["p"]) + str(r["last_error"]) for r in rows]

    texts = run(with_db(migrated_db, body))
    assert texts and all(password not in t for t in texts)


@pytest.mark.req("08:S-34")
@pytest.mark.req("08:S-33")
def test_retry_keeps_the_newer_trigger_and_both_payloads(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        kinds = ["model_run"]
        dedupe = f"model:{tenant}"
        first = await put(
            db, tenant, "model_run", "retry:first", dedupe_key=dedupe, payload={"input": "first"}
        )
        claimed = await queue.claim(db, kinds, 2, "host-a:1:a")
        assert claimed is not None and claimed.id == first
        second = await put(
            db, tenant, "model_run", "retry:second", dedupe_key=dedupe, payload={"input": "second"}
        )
        async with db.in_tenant(tenant) as tx:
            assert await queue.retry_later(tx, claimed, timedelta(minutes=1), "暂时不可用")
            # 新到的重复触发仍合并到唯一尚未认领的后继。
            assert (
                await queue.enqueue(
                    tx,
                    tenant_id=tenant,
                    kind="model_run",
                    idempotency_key="retry:duplicate",
                    dedupe_key=dedupe,
                )
                is None
            )
        a, b = await row(db, tenant, first), await row(db, tenant, second)
        assert (a["status"], a["attempts"], a["dedupe_key"]) == ("pending", 1, dedupe)
        assert (b["status"], b["attempts"], b["dedupe_key"]) == ("pending", 0, dedupe)
        assert a["payload"] == '{"input": "first"}'
        assert b["payload"] == '{"input": "second"}'
        assert 55 <= float(a["due_in"]) <= 60
        # 两条各自保留,并不允许并发执行同一个去重键。
        await make_due(db, tenant, first)
        other = await Database.open(migrated_db.app_secret, max_size=2, application_name="df-race")
        try:
            got = await asyncio.gather(
                queue.claim(db, kinds, 2, "host-a:1:a"),
                queue.claim(other, kinds, 2, "host-b:1:b"),
            )
            claimed_once = [j for j in got if j is not None]
            assert len(claimed_once) == 1
            active = claimed_once[0]
            assert active.id in (first, second)
            assert await queue.claim(other, kinds, 2, "host-b:1:b") is None
            async with db.in_tenant(tenant) as tx:
                assert await queue.finish(tx, active, "done")
            remaining = await queue.claim(other, kinds, 2, "host-b:1:b")
            assert remaining is not None and {active.id, remaining.id} == {first, second}
            async with db.in_tenant(tenant) as tx:
                assert await queue.finish(tx, remaining, "done")
            a, b = await row(db, tenant, first), await row(db, tenant, second)
            assert (a["status"], a["attempts"], b["status"], b["attempts"]) == (
                "done",
                2,
                "done",
                1,
            )
        finally:
            await other.close()

    run(with_db(migrated_db, body))


@pytest.mark.req("08:S-32")
def test_recovery_keeps_pending_successor_and_healthy_same_host_worker(
    migrated_db: MetaDb,
) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        dedupe = f"model:{tenant}"
        first = await put(db, tenant, "model_run", "recover:first", dedupe_key=dedupe)
        old = await queue.claim(db, ["model_run"], 5, "same-host:11:old")
        assert old is not None and old.id == first
        second = await put(db, tenant, "model_run", "recover:next", dedupe_key=dedupe)
        healthy = await put(db, tenant, "audit_verify", "recover:healthy")
        live_job = await queue.claim(db, ["audit_verify"], 5, "same-host:22:healthy")
        assert live_job is not None and live_job.id == healthy
        async with db.platform() as tx:
            await tx.execute(
                """INSERT INTO df.df_worker_heartbeats
                     (worker_id, host, role, version, started_at, beat_at, running_jobs)
                   VALUES ('same-host:22:healthy', 'same-host', 'worker', 'test',
                           clock_timestamp(), clock_timestamp(), 1)"""
            )
        assert await queue.release_host(db, "same-host") == 1
        a, b, h = [await row(db, tenant, i) for i in (first, second, healthy)]
        assert (a["status"], a["attempts"]) == ("pending", 1)
        assert (b["status"], b["attempts"]) == ("pending", 0)
        assert (h["status"], h["locked_by"]) == ("running", "same-host:22:healthy")
        assert await queue.heartbeat(db, live_job)

    run(with_db(migrated_db, body))


@pytest.mark.req("08:S-32")
def test_expired_lease_cannot_renew_or_write_even_before_reclaim(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        job_id = await put(db, tenant)
        mine = await queue.claim(db, KINDS, 2, "host-a:1:a")
        assert mine is not None
        await expire_lease(db, tenant, job_id)
        assert not await queue.heartbeat(db, mine)
        async with db.in_tenant(tenant) as tx:
            assert not await queue.finish(tx, mine, "done")
            assert not await queue.retry_later(tx, mine, timedelta(minutes=1), "过期")
        replacement = await queue.claim(db, KINDS, 2, "host-b:1:b")
        assert replacement is not None and replacement.id == job_id
        assert replacement.attempts == 2

    run(with_db(migrated_db, body))


@pytest.mark.req("05:05-07")
def test_forward_migration_preserves_existing_running_job_and_pending_successor(
    ns_empty_db: MetaDb,
) -> None:
    files = migrate.load_migrations()
    old = files[:9]
    assert old[-1].version == "0009_audit"
    assert run(migrate.migrate(ns_empty_db.owner_secret, APP_VERSION, old)).current == tuple(
        m.version for m in old
    )

    async def seed(db: Database) -> tuple[Job, UUID]:
        tenant = await new_tenant(db)
        key = f"model:{tenant}"
        first = await put(
            db, tenant, "model_run", "upgrade:first", dedupe_key=key, payload={"version": 1}
        )
        claimed = await queue.claim(db, ["model_run"], 2, "host-a:1:a")
        assert claimed is not None and claimed.id == first
        second = await put(
            db, tenant, "model_run", "upgrade:second", dedupe_key=key, payload={"version": 2}
        )
        return claimed, second

    claimed, followup_id = run(with_db(ns_empty_db, seed))
    old_records = run(
        ns_empty_db.super_execute("SELECT version, sha256 FROM df.df_schema_migrations")
    )
    statement = """SELECT id, tenant_id, kind, status, attempts, dedupe_key, idempotency_key,
                          payload, locked_by, locked_until, run_at
                     FROM df.df_jobs ORDER BY id"""
    jobs_before = run(ns_empty_db.super_execute(statement))
    report = run(migrate.migrate(ns_empty_db.owner_secret, APP_VERSION))
    assert report.applied == tuple(m.version for m in files[9:])
    assert "0010_jobs_recovery" in report.applied
    records = run(ns_empty_db.super_execute("SELECT version, sha256 FROM df.df_schema_migrations"))
    digests = {r["version"]: r["sha256"] for r in records}
    assert all(digests[r["version"]] == r["sha256"] for r in old_records)
    assert run(ns_empty_db.super_execute(statement)) == jobs_before

    async def after(db: Database) -> None:
        async with db.in_tenant(claimed.tenant_id) as tx:
            assert await queue.retry_later(tx, claimed, timedelta(minutes=1), "续调")
        assert (await row(db, claimed.tenant_id, claimed.id))["status"] == "pending"
        assert (await row(db, claimed.tenant_id, followup_id))["status"] == "pending"

    run(with_db(ns_empty_db, after))
