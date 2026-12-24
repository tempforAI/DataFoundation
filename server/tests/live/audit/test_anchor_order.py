"""Regression for out-of-order commits and old audit anchors (05 §10; 15:V-21)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest

from datafoundation.audit.anchor import anchor_tenant, chain_digest, verify_tenant
from datafoundation.audit.oplog import SYSTEM, record
from datafoundation.store import CheckViolation, Database, Tx, migrate
from tests.support.clock import FrozenClock
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import APP_VERSION, with_db

pytestmark = [pytest.mark.live, pytest.mark.req("15:V-21")]


async def _tenant(meta: MetaDb) -> UUID:
    tenant = uuid4()
    await meta.super_execute("INSERT INTO df.tenants(id,name) VALUES($1,'test')", tenant)
    return tenant


async def _now(db: Database) -> datetime:
    async with db.platform() as tx:
        result: datetime = await tx.fetchval("SELECT clock_timestamp()")
        return result


async def _operation(tx: Tx, tenant: UUID, name: str) -> int:
    event_id = await record(
        tx, tenant_id=tenant, action="source.create", actor=SYSTEM, target_name=name
    )
    return int(await tx.fetchval("SELECT seq FROM df.audit_log WHERE id=$1", event_id))


async def _access(tx: Tx, tenant: UUID, when: datetime, explicit_seq: int) -> int:
    return int(
        await tx.fetchval(
            """INSERT INTO df.access_log
                (tenant_id,occurred_at,seq,request_id,channel,origin,principal_kind,principal_id,
                 status)
                VALUES($1,$2,$3,$4,'web','console','system','system','ok') RETURNING seq""",
            tenant,
            when,
            explicit_seq,
            uuid4(),
        )
    )


async def _waiters(meta: MetaDb, n: int) -> None:
    """Observe actual lock waits, not a guessed interleaving based on sleep."""
    async with asyncio.timeout(5):
        while True:
            rows = await meta.super_execute(
                """SELECT count(*) AS n FROM pg_locks l JOIN pg_stat_activity a USING(pid)
                    WHERE a.datname = $1 AND a.application_name = 'df-audit-order-test'
                      AND l.locktype = 'advisory' AND NOT l.granted""",
                meta.name,
            )
            if rows[0]["n"] >= n:
                return
            await asyncio.sleep(0.025)


@pytest.mark.parametrize("kind", ["operation", "access"])
def test_waits_before_seq_assignment_and_anchor_does_not_skip(
    migrated_db: MetaDb, kind: str
) -> None:
    async def body() -> None:
        tenant = await _tenant(migrated_db)
        other = await _tenant(migrated_db)
        db = await Database.open(
            migrated_db.app_secret, max_size=5, application_name="df-audit-order-test"
        )
        try:
            now = await _now(db)
            clock = FrozenClock(now + timedelta(minutes=3))

            async def append(tx: Tx, t: UUID, name: str) -> int:
                if kind == "access":
                    return await _access(tx, t, now, 999999)
                return await _operation(tx, t, name)

            async def second() -> int:
                async with db.in_tenant(tenant) as tx:
                    return await append(tx, tenant, "second")

            # With the old allocation, the second transaction could commit and
            # anchor_tenant could anchor it while this first transaction was open.
            async with db.in_tenant(tenant) as t1:
                first = await append(t1, tenant, "first")
                second_task = asyncio.create_task(second())
                await _waiters(migrated_db, 1)
                anchor_task = asyncio.create_task(anchor_tenant(db, tenant, clock, kind))
                await _waiters(migrated_db, 2)
                # Different tenants must not contend on the advisory lock.
                async with db.in_tenant(other) as tx:
                    interleaved = await asyncio.wait_for(append(tx, other, "other"), timeout=3)
                assert first < interleaved
                assert not second_task.done() and not anchor_task.done()
            second_seq = await asyncio.wait_for(second_task, timeout=5)
            await asyncio.wait_for(anchor_task, timeout=5)
            assert interleaved < second_seq

            # A transaction consumed a sequence value but then rolled back.
            with pytest.raises(RuntimeError, match="rollback"):
                async with db.in_tenant(tenant) as tx:
                    rolled = await append(tx, tenant, "rollback")
                    raise RuntimeError("rollback")
            async with db.in_tenant(tenant) as tx:
                last = await append(tx, tenant, "after rollback")
            assert second_seq < rolled < last
            await anchor_tenant(db, tenant, clock, kind)
            assert await anchor_tenant(db, tenant, clock, kind) is None
            async with db.in_tenant(tenant) as tx:
                total = await tx.fetchval(
                    "SELECT sum(row_count) FROM df.audit_anchors WHERE log_kind=$1", kind
                )
                high_water = await tx.fetchval(
                    "SELECT max(to_seq) FROM df.audit_anchors WHERE log_kind=$1", kind
                )
            assert total == 3 and high_water == last
            assert (await verify_tenant(db, tenant, clock, log_kind=kind)).status == "ok"
        finally:
            await db.close()

    run(body())


def test_ineligible_low_seq_blocks_backdated_event(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant = await _tenant(migrated_db)
        now = await _now(db)
        async with db.in_tenant(tenant) as tx:
            first = await _access(tx, tenant, now, 999999)
            second = await _access(tx, tenant, now - timedelta(minutes=5), 42)
        assert first < second and first != 999999 and second != 42
        # Neither a later backdated row nor an obsolete anchor writer may
        # move the durable watermark beyond the first still-recent event.
        early = FrozenClock(now + timedelta(seconds=10))
        assert await anchor_tenant(db, tenant, early, "access") is None
        with pytest.raises(CheckViolation):
            async with db.in_tenant(tenant) as tx:
                await tx.execute("SET LOCAL timezone = 'UTC'")
                docs = await tx.fetch(
                    """SELECT (to_jsonb(t) - 'seq')::text AS doc FROM df.access_log t
                        WHERE seq=$1""",
                    second,
                )
                digest = chain_digest(None, [str(docs[0]["doc"])])
                await tx.execute(
                    """INSERT INTO df.audit_anchors
                         (tenant_id,log_kind,from_seq,to_seq,row_count,digest)
                       VALUES($1,'access',$2,$2,1,$3)""",
                    tenant,
                    second,
                    digest,
                )
        later = FrozenClock(now + timedelta(minutes=3))
        made = await anchor_tenant(db, tenant, later, "access")
        assert made is not None and (made.from_seq, made.to_seq, made.row_count) == (
            first,
            second,
            2,
        )
        assert (await verify_tenant(db, tenant, later, log_kind="access")).status == "ok"

    run(with_db(migrated_db, body))


def test_forward_migration_preserves_published_digest_and_exposes_old_gap(
    ns_empty_db: MetaDb,
) -> None:
    files = migrate.load_migrations()
    baseline = [m for m in files if m.version < "0011_audit_anchor_order"]
    run(migrate.migrate(ns_empty_db.owner_secret, APP_VERSION, baseline))

    async def historical(db: Database) -> tuple[UUID, UUID, bytes]:
        tenant = await _tenant(ns_empty_db)
        # Reproduce the original bug using the original DDL and original
        # anchor selection. No trigger is disabled and no prior digest altered.
        async with db.in_tenant(tenant) as first:
            lower = await _operation(first, tenant, "late-commit")
            async with db.in_tenant(tenant) as second:
                higher = await _operation(second, tenant, "early-commit")
            assert lower < higher
            async with db.in_tenant(tenant) as tx:
                await tx.execute("SET LOCAL timezone = 'UTC'")
                docs = await tx.fetch(
                    """SELECT (to_jsonb(t) - 'seq')::text AS doc FROM df.audit_log t
                        ORDER BY seq"""
                )
                assert len(docs) == 1
                digest = chain_digest(None, [str(docs[0]["doc"])])
                old_id = await tx.fetchval(
                    """INSERT INTO df.audit_anchors
                         (tenant_id,log_kind,from_seq,to_seq,row_count,digest)
                       VALUES($1,'operation',$2,$2,1,$3) RETURNING id""",
                    tenant,
                    higher,
                    digest,
                )
                assert isinstance(old_id, UUID)
        return tenant, old_id, digest

    # Original with_db pool is size 2; the controlled historical interleave
    # needs 3 simultaneous connections.
    async def create_history() -> tuple[UUID, UUID, bytes]:
        db = await Database.open(
            ns_empty_db.app_secret, max_size=3, application_name="audit-history-test"
        )
        try:
            return await historical(db)
        finally:
            await db.close()

    tenant, old_id, digest = run(create_history())
    run(migrate.migrate(ns_empty_db.owner_secret, APP_VERSION, files))

    async def verify(db: Database) -> None:
        async with db.in_tenant(tenant) as tx:
            assert (
                bytes(await tx.fetchval("SELECT digest FROM df.audit_anchors WHERE id=$1", old_id))
                == digest
            )
            assert (
                await tx.fetchval(
                    """SELECT count(*) FROM df.audit_integrity_checks
                    WHERE status='mismatch' AND first_bad_anchor_id=$1
                      AND detail->>'reason'='historical_unanchored_seq'""",
                    old_id,
                )
                == 1
            )
        now = FrozenClock(await _now(db) + timedelta(minutes=3))
        result = await verify_tenant(db, tenant, now)
        assert (result.status, result.first_bad_anchor_id) == ("mismatch", old_id)
        # An old verifier cannot append an "ok" check and report a clean chain.
        with pytest.raises(CheckViolation):
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """INSERT INTO df.audit_integrity_checks(tenant_id,status,detail)
                       VALUES($1,'ok','{"log_kind":"operation"}')""",
                    tenant,
                )

    run(with_db(ns_empty_db, verify))
