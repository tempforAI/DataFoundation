"""档 1 维护任务:排程、审计锚定与校验、保留清理、平台维护(14 §8.4;08 §8.2;15 T-21;05 §14.1)。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import asyncpg
import pytest

from datafoundation.audit.anchor import anchor_tenant, verify_tenant
from datafoundation.jobs import maintenance, queue
from datafoundation.jobs.executor import Executor
from datafoundation.jobs.runtime import build_registry
from datafoundation.store import Database, StoreError, migrate
from datafoundation.store.maintenance import run_platform_maintenance
from datafoundation.tenancy.provision import suspend_tenant
from tests.live.jobs.support import db_clock, db_now, make_due, row, settings_for
from tests.support.clock import FrozenClock
from tests.support.metadb import NS_OWNER, MetaCluster, MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_tenant

pytestmark = pytest.mark.live

SHANGHAI = ZoneInfo("Asia/Shanghai")  # tests.support.tenants 造的快照时区


async def jobs_of(db: Database, tenant: uuid.UUID, kind: str) -> list[Mapping[str, Any]]:
    async with db.in_tenant(tenant) as tx:
        return list(
            await tx.fetch(
                "SELECT * FROM df.df_jobs WHERE kind = $1 ORDER BY created_at, run_at", kind
            )
        )


def worker(db: Database, meta: MetaDb, clock: FrozenClock) -> Executor:
    registry = build_registry(settings_for(meta))
    return Executor(
        db, registry, clock, worker_id="host-m:1:aaaa", role="worker", concurrency=2, tenant_limit=4
    )


@pytest.mark.req("14:14-21")
def test_periodic_jobs_are_scheduled_once_per_active_tenant_in_business_time(
    migrated_db: MetaDb,
) -> None:
    async def body(db: Database) -> None:
        active = await new_tenant(db)
        paused = await new_tenant(db)
        await suspend_tenant(db, paused, "operator", await db_clock(db))
        clock = await db_clock(db)
        assert await maintenance.ensure_periodic(db, clock) == 3
        assert await maintenance.ensure_periodic(db, clock) == 0  # 已有「下一次」不再补排
        for kind, local in (
            ("audit_verify", (5, 0)),
            ("retention_cleanup", (4, 45)),
        ):
            (job,) = await jobs_of(db, active, kind)
            at = job["run_at"].astimezone(SHANGHAI)
            assert (at.hour, at.minute) == local and job["run_at"] > clock.now()
            assert job["priority"] == -10
            prefix = "retention" if kind == "retention_cleanup" else kind
            assert job["idempotency_key"] == f"{prefix}:{active}:{at:%Y-%m-%d}"
        (anchor_job,) = await jobs_of(db, active, "audit_anchor")
        assert anchor_job["run_at"].minute % 5 == 0
        assert anchor_job["run_at"] - clock.now() <= timedelta(minutes=5)
        assert await jobs_of(db, paused, "audit_anchor") == []

    run(with_db(migrated_db, body))


async def _audit_rows(db: Database, tenant: uuid.UUID) -> None:
    """一行操作审计、一行访问审计,时间在锚定窗口(现在 − 60 秒)之前。"""
    async with db.in_tenant(tenant) as tx:
        await tx.execute(
            """INSERT INTO df.audit_log (tenant_id, occurred_at, actor_kind, action)
               VALUES ($1, clock_timestamp() - interval '5 minutes', 'system', 'test.audit')""",
            tenant,
        )
        await tx.execute(
            """INSERT INTO df.access_log (tenant_id, occurred_at, request_id, channel, origin,
                                          principal_kind, principal_id, status)
               VALUES ($1, clock_timestamp() - interval '5 minutes', gen_random_uuid(), 'sql',
                       'console', 'system', 'system', 'ok')""",
            tenant,
        )


@pytest.mark.req("15:V-21")
@pytest.mark.req("14:14-21")
def test_anchor_and_verify_jobs_run_and_chain_the_next_occurrence(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        await _audit_rows(db, tenant)
        clock = await db_clock(db)
        # Tenant provisioning inserted an earlier, recent operation log.
        # The ordered anchor now waits for the complete prefix to mature.
        clock.advance(seconds=61)
        await maintenance.ensure_periodic(db, clock)
        for kind in ("audit_anchor", "audit_verify"):
            (job,) = await jobs_of(db, tenant, kind)
            await make_due(db, tenant, job["id"])
        await worker(db, migrated_db, clock).run_until_idle()
        async with db.in_tenant(tenant) as tx:
            anchors = await tx.fetch("SELECT log_kind, row_count FROM df.audit_anchors")
            checks = await tx.fetch("SELECT status, detail FROM df.audit_integrity_checks")
        kinds = {a["log_kind"]: a["row_count"] for a in anchors}
        assert kinds["access"] == 1 and kinds["operation"] >= 1
        assert sorted(c["status"] for c in checks) == ["ok", "ok"]
        for kind in ("audit_anchor", "audit_verify"):
            done, following = await jobs_of(db, tenant, kind)
            assert done["status"] == "done" and following["status"] == "pending"
            # 同一事务里排了下一次:严格晚于这一次的计划时刻,且只有一条
            assert following["run_at"] > clock.now()
        anchored = await jobs_of(db, tenant, "audit_anchor")
        assert '"anchored_rows"' in str(anchored[0]["result"])

    run(with_db(migrated_db, body))


@pytest.mark.req("14:14-21")
def test_retention_job_deletes_only_expired_rows(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> Mapping[str, Any]:
        tenant = await new_tenant(db)
        old = await _finished_job(db, tenant, "old", timedelta(days=31))
        fresh = await _finished_job(db, tenant, "fresh", timedelta(days=29))
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.zens_used_jti (tenant_id, jti, purpose, exp) VALUES
                     ($1, gen_random_uuid(), 'action', clock_timestamp() - interval '2 minutes'),
                     ($1, gen_random_uuid(), 'action', clock_timestamp() + interval '2 minutes')""",
                tenant,
            )
            await tx.execute(
                """INSERT INTO df.notifications (tenant_id, user_id, kind, title, created_at)
                   VALUES ($1, gen_random_uuid(), 'system', '旧',
                           clock_timestamp() - interval '91 days'),
                          ($1, gen_random_uuid(), 'system', '新', clock_timestamp())""",
                tenant,
            )
        clock = await db_clock(db)
        await maintenance.ensure_periodic(db, clock)
        (job,) = await jobs_of(db, tenant, "retention_cleanup")
        await make_due(db, tenant, job["id"])
        await worker(db, migrated_db, clock).run_until_idle()
        async with db.in_tenant(tenant) as tx:
            left = {
                "jti": await tx.fetchval("SELECT count(*) FROM df.zens_used_jti"),
                "notes": await tx.fetchval("SELECT title FROM df.notifications"),
                "jobs": {
                    r["id"]
                    for r in await tx.fetch(
                        "SELECT id FROM df.df_jobs WHERE id = ANY($1::uuid[])", [old, fresh]
                    )
                },
            }
        done = await row(db, tenant, job["id"])
        assert done["status"] == "done", done["last_error"]  # 每条规则都在真表上执行成功
        return left | {"fresh": fresh}

    left = run(with_db(migrated_db, body))
    assert left["jti"] == 1 and left["notes"] == "新"
    assert left["jobs"] == {left["fresh"]}


async def _finished_job(db: Database, tenant: uuid.UUID, key: str, age: timedelta) -> uuid.UUID:
    async with db.in_tenant(tenant) as tx:
        job_id = await queue.enqueue(
            tx, tenant_id=tenant, kind="source_health", idempotency_key=f"health:{tenant}:{key}"
        )
        await tx.execute(
            """UPDATE df.df_jobs SET status = 'done', finished_at = clock_timestamp() - $2::interval
                WHERE id = $1""",
            job_id,
            age,
        )
    assert job_id is not None
    return job_id


@pytest.mark.req("15:D-13")
@pytest.mark.req("14:14-21")
def test_platform_maintenance_manages_partitions_and_append_only_retention(
    migrated_db: MetaDb,
) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        now = await db_now(db)
        # 一个很久以前的整月分区(属主建),应被删;当月及以后的分区保留
        await _owner(migrated_db, _OLD_PARTITION)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.audit_log (tenant_id, occurred_at, actor_kind, action) VALUES
                     ($1, $2::timestamptz - interval '402 days', 'system', 'test.old'),
                     ($1, $2::timestamptz - interval '399 days', 'system', 'test.kept')""",
                tenant,
                now,
            )
        report = await run_platform_maintenance(
            migrated_db.owner_secret, runtime_db=db, access_log_retention_days=180, now=now
        )
        assert not report.skipped
        assert report.partitions_dropped == 1 and report.default_partition_rows == 0
        assert report.audit_rows_deleted == 1
        parts = await _owner(
            migrated_db,
            """SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
                WHERE i.inhparent = 'df.access_log'::regclass ORDER BY 1""",
        )
        names = [p["relname"] for p in parts]
        assert "access_log_202501" not in names
        month = datetime(now.year, now.month, 1, tzinfo=UTC)
        assert f"access_log_{month:%Y%m}" in names and len(names) >= 5  # 当月 + 3 个月 + 默认
        async with db.in_tenant(tenant) as tx:
            actions = [r["action"] for r in await tx.fetch("SELECT action FROM df.audit_log")]
        assert "test.old" not in actions and "test.kept" in actions
        # df_app 不能自己删分区(只增表的清理是属主的事,15 T-21 第 1 条)
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await migrated_db.app_fetch("SELECT df.drop_access_log_partitions_before(now())")

    run(with_db(migrated_db, body))


_OLD_PARTITION = """CREATE TABLE df.access_log_202501 PARTITION OF df.access_log
                    FOR VALUES FROM ('2025-01-01 00:00+00') TO ('2025-02-01 00:00+00')"""


async def _owner(meta: MetaDb, sql: str) -> list[Any]:
    return await meta.owner_fetch(sql)


def test_platform_maintenance_runs_on_one_instance_at_a_time(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> bool:
        conn = await asyncpg.connect(migrated_db.owner_dsn)
        try:
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(df.advisory_key('df_platform_maint'))"
                )
                report = await run_platform_maintenance(
                    migrated_db.owner_secret,
                    runtime_db=db,
                    access_log_retention_days=180,
                    now=datetime.now(UTC),
                )
        finally:
            await conn.close()
        return report.skipped

    assert run(with_db(migrated_db, body)) is True


def test_platform_tick_runs_first_then_waits_for_0430_and_cleans_platform_tables(
    migrated_db: MetaDb,
) -> None:
    async def body(db: Database) -> tuple[bool, bool, int]:
        async with db.platform() as tx:
            await tx.execute(
                """INSERT INTO df.sso_login_states
                     (txn_hash, state, nonce_hash, code_verifier, target_path,
                      created_at, expires_at)
                   VALUES ($1, $2, $1, $3, '/app/', clock_timestamp() - interval '20 minutes',
                           clock_timestamp() - interval '11 minutes')""",
                uuid.uuid4().bytes * 2,
                "s" * 22,
                "v" * 43,
            )
        clock = await db_clock(db)
        platform = maintenance.PlatformMaintenance(
            db, migrated_db.owner_secret, clock, access_log_retention_days=180
        )
        first = await platform.tick()
        second = await platform.tick()
        assert platform.next_at is not None
        local = platform.next_at.astimezone(ZoneInfo("UTC"))  # 未配对:业务时区按 UTC
        assert (local.hour, local.minute) == (4, 30)
        async with db.platform() as tx:
            left = int(await tx.fetchval("SELECT count(*) FROM df.sso_login_states"))
        return first, second, left

    assert run(with_db(migrated_db, body)) == (True, False, 0)


def test_concurrent_refill_from_two_instances_schedules_one_next_per_kind(
    migrated_db: MetaDb,
) -> None:
    async def body(db: Database) -> list[int]:
        tenant = await new_tenant(db)
        clock = await db_clock(db)
        await asyncio.gather(*(maintenance.ensure_periodic(db, clock) for _ in range(4)))
        return [len(await jobs_of(db, tenant, p.kind)) for p in maintenance.PERIODIC]

    assert run(with_db(migrated_db, body)) == [1, 1, 1]


def test_platform_retention_preserves_late_anchored_rows_until_anchor_expires(
    migrated_db: MetaDb,
) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        now = await db_now(db)
        await _owner(migrated_db, _OLD_PARTITION)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.audit_log (tenant_id, occurred_at, actor_kind, action)
                   VALUES ($1, $2::timestamptz - interval '402 days', 'system', 'test.delayed')""",
                tenant,
                now,
            )
            await tx.execute(
                """INSERT INTO df.access_log (tenant_id, occurred_at, request_id, channel, origin,
                                               principal_kind, principal_id, status)
                   VALUES ($1, '2025-01-15 00:00+00', gen_random_uuid(), 'sql', 'console',
                           'system', 'system', 'ok')""",
                tenant,
            )
        clock = FrozenClock(now + timedelta(minutes=2))
        assert await anchor_tenant(db, tenant, clock, "operation") is not None
        assert await anchor_tenant(db, tenant, clock, "access") is not None

        report = await run_platform_maintenance(
            migrated_db.owner_secret, runtime_db=db, access_log_retention_days=180, now=clock.now()
        )
        assert report.audit_rows_deleted == 0
        async with db.in_tenant(tenant) as tx:
            assert (
                await tx.fetchval("SELECT count(*) FROM df.audit_log WHERE action = 'test.delayed'")
                == 1
            )
            assert await tx.fetchval("SELECT count(*) FROM df.access_log") == 1
        assert (await verify_tenant(db, tenant, clock)).status == "ok"
        assert (
            await verify_tenant(db, tenant, clock, log_kind="access", retention_days=180)
        ).status == "ok"

        # Once the anchors themselves expire, ordinary retention can resume.
        later = FrozenClock(clock.now() + timedelta(days=402))
        report = await run_platform_maintenance(
            migrated_db.owner_secret, runtime_db=db, access_log_retention_days=180, now=later.now()
        )
        assert report.audit_rows_deleted >= 1
        async with db.in_tenant(tenant) as tx:
            assert (
                await tx.fetchval("SELECT count(*) FROM df.audit_log WHERE action = 'test.delayed'")
                == 0
            )
            assert await tx.fetchval("SELECT count(*) FROM df.access_log") == 0
        assert (await verify_tenant(db, tenant, later)).status == "ok"
        assert (
            await verify_tenant(db, tenant, later, log_kind="access", retention_days=180)
        ).status == "ok"

    run(with_db(migrated_db, body))


def test_platform_retention_does_not_wait_behind_active_audit_transaction(
    migrated_db: MetaDb,
) -> None:
    async def body(db: Database) -> None:
        conn = await asyncpg.connect(migrated_db.owner_dsn)
        try:
            async with conn.transaction():
                await conn.execute("LOCK TABLE df.audit_log IN ACCESS SHARE MODE")
                with pytest.raises(StoreError) as error:
                    await asyncio.wait_for(
                        run_platform_maintenance(
                            migrated_db.owner_secret,
                            runtime_db=db,
                            access_log_retention_days=180,
                            now=datetime.now(UTC),
                        ),
                        timeout=5,
                    )
                assert error.value.sqlstate == "55P03"
        finally:
            await conn.close()
        report = await run_platform_maintenance(
            migrated_db.owner_secret,
            runtime_db=db,
            access_log_retention_days=180,
            now=datetime.now(UTC),
        )
        assert not report.skipped

    run(with_db(migrated_db, body))


@pytest.mark.parametrize("wrong_kind", ["other_df", "zens_signature"])
def test_platform_maintenance_wrong_database_fails_before_any_mutation(
    migrated_db: MetaDb, meta_cluster: MetaCluster, wrong_kind: str
) -> None:
    with meta_cluster.database(NS_OWNER) as wrong:
        if wrong_kind == "other_df":
            run(migrate.migrate(wrong.owner_secret, "0.1.0-test"))

            async def seed_wrong(db: Database) -> None:
                tenant = await new_tenant(db)
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        """INSERT INTO df.audit_log (tenant_id, occurred_at, actor_kind, action)
                           VALUES ($1, clock_timestamp() - interval '402 days',
                                   'system', 'test.wrong_db')""",
                        tenant,
                    )
                await _owner(wrong, _OLD_PARTITION)

            run(with_db(wrong, seed_wrong))
            expected_reason = "admin_target_mismatch"
        else:
            run(wrong.owner_fetch("CREATE TABLE public.ext_installations (id integer)"))
            run(wrong.owner_fetch("INSERT INTO public.ext_installations VALUES (7)"))
            expected_reason = "zens_signature_table"

        async def wrong_state() -> tuple[object, ...]:
            if wrong_kind == "other_df":
                audit = await wrong.owner_fetch(
                    "SELECT id, seq, action FROM df.audit_log ORDER BY seq"
                )
                parts = await wrong.owner_fetch(
                    """SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
                        WHERE i.inhparent = 'df.access_log'::regclass ORDER BY 1"""
                )
                return (audit, parts)
            row = await wrong.owner_fetch("SELECT id FROM public.ext_installations")
            df_schema = await wrong.owner_fetch("SELECT to_regnamespace('df')")
            return (row, df_schema)

        async def body(db: Database) -> None:
            before = await wrong_state()
            clock = await db_clock(db)
            platform = maintenance.PlatformMaintenance(
                db, wrong.owner_secret, clock, access_log_retention_days=180
            )
            with pytest.raises(StoreError, match=expected_reason):
                await platform.run_once(clock.now())
            assert await wrong_state() == before

        run(with_db(migrated_db, body))
