"""Future actual PG lock control proof; no native write or production registry."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import asyncpg
import pytest

from datafoundation.config import Role, load_settings
from datafoundation.jobs.queue import claim, enqueue
from datafoundation.store import Database, lake_write_session
from datafoundation.store.lake_write_lock import RawLakeWriterKey
from datafoundation.store.lake_write_session import (
    LakeWriteLockLost,
    RawSyncLease,
    acquire_reserved_raw_sync_lock,
)
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_actual_unused_reserved_raw_control_session(request: pytest.FixtureRequest) -> None:
    meta: MetaDb = request.getfixturevalue("migrated_db")
    settings = load_settings(
        base_env(
            db_url=meta.app_dsn,
            admin_url=meta.owner_dsn,
            DF_TIER="2",
            DF_DB_POOL_SIZE="2",
            DF_WORKER_CONCURRENCY="1",
        ),
        Role.WORKER,
        phase=2,
    )

    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        source, dataset, sync_id, run_id = (uuid4() for _ in range(4))
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.sources(id,tenant_id,key,name,type,max_concurrency,owner_id)
                   VALUES($1,$2,'orders','Synthetic orders','postgresql',2,$3)""",
                source,
                tenant,
                owner.user_id,
            )
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,origin,source_id,owner_id)
                   VALUES($1,$2,'orders','orders','federated','table',$3,$4)""",
                dataset,
                tenant,
                source,
                owner.user_id,
            )
            await tx.execute(
                """INSERT INTO df.syncs(id,tenant_id,name,source_dataset_id,target_name,mode,
                       schedule,owner_id)
                   VALUES($1,$2,'Synthetic sync',$3,'raw_orders','full','{"type":"manual"}',$4)""",
                sync_id,
                tenant,
                dataset,
                owner.user_id,
            )
            job_id = await enqueue(
                tx,
                tenant_id=tenant,
                kind="sync_run",
                target_id=sync_id,
                payload={"run_id": str(run_id)},
                idempotency_key=f"lock-test:{run_id}",
            )
            assert job_id is not None
            await tx.execute(
                """INSERT INTO df.sync_runs(id,tenant_id,sync_id,trigger,status,mode,job_id)
                   VALUES($1,$2,$3,'manual','running','full',$4)""",
                run_id,
                tenant,
                sync_id,
                job_id,
            )
            updated = await tx.fetchval("SELECT updated_at FROM df.syncs WHERE id=$1", sync_id)
        job = await claim(db, ("sync_run",), 2, "synthetic-write-lock")
        assert job is not None and job.id == job_id
        key = RawLakeWriterKey(tenant, "raw_orders")
        lease = RawSyncLease(
            tenant,
            job.id,
            sync_id,
            run_id,
            job.attempts,
            job.locked_by,
            updated,
            asyncio.Event(),
        )
        # Independent actual same-role connection, not a second process
        # (cross-process fault proof remains separately required).
        peer = await asyncpg.connect(meta.app_dsn)
        holder = None
        try:
            k = await peer.fetchval("SELECT df.advisory_key($1)", key.name)
            # Real conflicting session holds key; see the control backend
            # actually polling pg_try_advisory_lock before cancellation.
            assert await peer.fetchval("SELECT pg_try_advisory_lock($1::bigint)", k) is True
            waiting = asyncio.create_task(
                acquire_reserved_raw_sync_lock(db, settings, key, lease, timeout_s=5)
            )
            try:
                async with asyncio.timeout(3):
                    while True:
                        waiting_backend = await peer.fetchrow(
                            """SELECT pid,backend_start FROM pg_stat_activity
                               WHERE application_name='df-test'
                                 AND query LIKE 'SELECT pg_catalog.pg_try_advisory_lock%'
                                 AND pid<>pg_backend_pid()"""
                        )
                        if waiting_backend is not None:
                            break
                        assert not waiting.done()
                        await asyncio.sleep(0.01)
                assert not waiting.done() and lake_write_session._SLOT.locked()
                waiting.cancel()
                await asyncio.sleep(0)
                waiting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiting
                assert not lake_write_session._SLOT.locked()
                assert (
                    await peer.fetchval(
                        "SELECT count(*) FROM pg_stat_activity WHERE pid=$1 AND backend_start=$2",
                        waiting_backend["pid"],
                        waiting_backend["backend_start"],
                    )
                    == 0
                )
                # The unrelated physical lock is not disturbed by cancellation.
                assert (
                    await peer.fetchval(
                        "SELECT count(*) FROM pg_locks WHERE pid=pg_backend_pid() "
                        "AND locktype='advisory' AND granted"
                    )
                    == 1
                )
            finally:
                if not waiting.done():
                    waiting.cancel()
                    await asyncio.gather(waiting, return_exceptions=True)
                assert await peer.fetchval("SELECT pg_advisory_unlock($1::bigint)", k) is True

            # Terminate only the test-owned actual control backend. Lock loss
            # is NOT native cleanup/commit evidence, and unused control close
            # must never report success merely because server session vanished.
            holder = await acquire_reserved_raw_sync_lock(db, settings, key, lease, timeout_s=5)
            lost_session = holder._session
            assert lost_session is not None
            control = await asyncpg.connect(meta.super_dsn)
            try:
                assert await control.fetchval("SELECT pg_terminate_backend($1)", lost_session.pid)
                async with asyncio.timeout(2):
                    while await peer.fetchval(
                        "SELECT count(*) FROM pg_stat_activity WHERE pid=$1 AND backend_start=$2",
                        lost_session.pid,
                        lost_session.backend_started_at,
                    ):
                        await asyncio.sleep(0.01)
            finally:
                await control.close()
            with pytest.raises(LakeWriteLockLost):
                await holder.assert_current()
            assert holder.lost.is_set() and lake_write_session._SLOT.locked()
            with pytest.raises(LakeWriteLockLost):
                await holder.close_unused()
            assert not lake_write_session._SLOT.locked()
            holder = None
            assert await peer.fetchval("SELECT pg_try_advisory_lock($1::bigint)", k) is True
            assert await peer.fetchval("SELECT pg_advisory_unlock($1::bigint)", k) is True

            # Preserve original real success/lease expiry/release assertions.
            holder = await acquire_reserved_raw_sync_lock(db, settings, key, lease, timeout_s=5)
            session = holder._session
            assert session is not None
            await holder.assert_current()
            k = await peer.fetchval("SELECT df.advisory_key($1)", key.name)
            assert await peer.fetchval("SELECT pg_try_advisory_lock($1::bigint)", k) is False
            other = await peer.fetchval(
                "SELECT df.advisory_key($1)", RawLakeWriterKey(tenant, "other").name
            )
            assert await peer.fetchval("SELECT pg_try_advisory_lock($1::bigint)", other) is True
            assert await peer.fetchval("SELECT pg_advisory_unlock($1::bigint)", other) is True
            # The spare real pool lane remains usable while lock is held.
            async with asyncio.timeout(2):
                async with db.in_tenant(tenant) as tx:
                    assert (
                        await tx.fetchval("SELECT id FROM df.df_jobs WHERE id=$1", job.id) == job.id
                    )
                    await tx.execute(
                        "UPDATE df.df_jobs SET locked_until=clock_timestamp()-interval '1 second' "
                        "WHERE id=$1",
                        job.id,
                    )
            with pytest.raises(LakeWriteLockLost):
                await holder.assert_current()
            await holder.close_unused()
            assert (
                await peer.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE pid=$1 AND backend_start=$2",
                    session.pid,
                    session.backend_started_at,
                )
                == 0
            )
            assert await peer.fetchval("SELECT pg_try_advisory_lock($1::bigint)", k) is True
            assert await peer.fetchval("SELECT pg_advisory_unlock($1::bigint)", k) is True
        finally:
            if holder is not None:
                await holder.close_unused()
            await peer.close()

    async def bounded_fixture() -> None:
        # This pool is test-owned; product quarantine is never refunded by
        # this teardown. If an actual held/uncertain holder prevents close,
        # bound the synthetic test, preserve its failure and terminate only
        # this fixture's own pool (no native work ever started here).
        db = await Database.open(meta.app_secret, max_size=2, application_name="df-test")
        try:
            await body(db)
        finally:
            try:
                async with asyncio.timeout(4):
                    await db.close()
            except TimeoutError:
                db.terminate()
                pytest.fail("synthetic raw-lock pool teardown timed out; cleanup unconfirmed")

    run(bounded_fixture())
