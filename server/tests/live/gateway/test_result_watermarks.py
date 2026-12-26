"""Real forward migration, concurrent RLS numbering, expiry and old-writer fence."""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import pytest

from datafoundation.gateway.result_cleanup import cleanup_expired_results, cleanup_tenant_results
from datafoundation.gateway.results import expand_results, register_result
from datafoundation.gateway.rewrite import GatewayError
from datafoundation.store import CheckViolation, Database, InsufficientPrivilege, Tx, migrate
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import APP_VERSION, with_db
from tests.support.tenants import new_tenant

pytestmark = pytest.mark.live


async def _old_insert(
    tx: Tx, tenant: UUID, user: UUID, turn: UUID, code: str, *, expired: bool = False
) -> None:
    await tx.execute(
        """WITH n AS (SELECT CASE WHEN $5::boolean THEN clock_timestamp()-interval '31 minutes'
                                 ELSE clock_timestamp() END AS t)
           INSERT INTO df.agent_results(tenant_id,user_id,turn_id,code,tool,logical_sql,
                                        columns,created_at,expires_at)
           SELECT $1,$2,$3,$4,'sql_query','SELECT 1','[]'::jsonb,t,t+interval '30 minutes'
           FROM n""",
        tenant,
        user,
        turn,
        code,
        expired,
    )


async def _new(db: Database, tenant: UUID, user: UUID, turn: UUID) -> str | None:
    async with db.in_tenant(tenant) as tx:
        return await register_result(tx, tenant, user, turn, "SELECT 1", (), ())


@pytest.mark.security
@pytest.mark.req("11:11-10")
def test_forward_watermark_and_cleanup(ns_empty_db: MetaDb) -> None:
    all_files = migrate.load_migrations()
    cutoff = next(
        i for i, file in enumerate(all_files) if file.version == "0016_agent_result_watermarks"
    )
    files = all_files[: cutoff + 1]
    assert files[-2].version == "0015_source_object_identity"
    assert files[-1].version == "0016_agent_result_watermarks"
    run(migrate.migrate(ns_empty_db.owner_secret, APP_VERSION, files[:-1]))
    user, old_turn, audit_turn = uuid4(), uuid4(), uuid4()

    async def old(db: Database) -> UUID:
        tenant = await new_tenant(db)
        async with db.in_tenant(tenant) as tx:
            await _old_insert(tx, tenant, user, old_turn, "r7", expired=True)
            await _old_insert(tx, tenant, user, old_turn, "r8")
            for _ in range(2):
                await tx.execute(
                    """INSERT INTO df.access_log(tenant_id,request_id,query_id,channel,origin,
                     principal_kind,principal_id,agent_turn_id,agent_tool,status)
                     VALUES($1,$2,$3,'agent','agent_tool','member',$4,$5,'sql_query','ok')""",
                    tenant,
                    uuid4(),
                    uuid4(),
                    str(user),
                    audit_turn,
                )
            # Tool-level access audit isn't a third query and must not count twice.
            await tx.execute(
                """INSERT INTO df.access_log(tenant_id,request_id,channel,origin,
                 principal_kind,principal_id,agent_turn_id,agent_tool,status)
                 VALUES($1,$2,'agent','agent_tool','member',$3,$4,'sql_query','ok')""",
                tenant,
                uuid4(),
                str(user),
                audit_turn,
            )
        return tenant

    tenant = run(with_db(ns_empty_db, old))
    report = run(migrate.migrate(ns_empty_db.owner_secret, APP_VERSION, files))
    assert report.applied == ("0016_agent_result_watermarks",)

    async def verify(db: Database) -> None:
        other = await new_tenant(db)
        async with db.in_tenant(tenant) as tx:
            rows = await tx.fetch("SELECT code,logical_sql FROM df.agent_results ORDER BY code")
            assert [(r["code"], r["logical_sql"]) for r in rows] == [
                ("r7", "SELECT 1"),
                ("r8", "SELECT 1"),
            ]
            assert await tx.fetchval("SELECT count(*) FROM df.agent_result_watermarks") == 2
            assert (
                await tx.fetchval(
                    "SELECT count(*) FROM df.access_log WHERE agent_turn_id=$1", audit_turn
                )
                == 3
            )
            with pytest.raises(GatewayError, match="dataset_not_found"):
                await expand_results(tx, "SELECT * FROM result.r7", tenant, user, old_turn, "agent")
            assert (
                await expand_results(tx, "SELECT * FROM result.r8", tenant, user, old_turn, "agent")
            )[1] == ("r8",)
        assert await cleanup_tenant_results(db, tenant) == 1
        assert await cleanup_tenant_results(db, tenant) == 0
        assert await _new(db, tenant, user, old_turn) == "r9"
        assert await _new(db, tenant, user, audit_turn) == "r3"
        # Old running writer must not reassign even when all result rows disappear.
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "DELETE FROM df.agent_results WHERE user_id=$1 AND turn_id=$2", user, old_turn
            )
        with pytest.raises(CheckViolation):
            async with db.in_tenant(tenant) as tx:
                await _old_insert(tx, tenant, user, old_turn, "r1")
        with pytest.raises(CheckViolation):
            async with db.in_tenant(tenant) as tx:
                await tx.execute("UPDATE df.agent_result_watermarks SET highest_code=1")
        assert await _new(db, tenant, user, old_turn) == "r10"
        # Other tenant sees none of the first tenant's counters and can use the
        # same UUID inputs independently. Cross-tenant direct mutation is denied.
        async with db.in_tenant(other) as tx:
            assert await tx.fetchval("SELECT count(*) FROM df.agent_result_watermarks") == 0
        with pytest.raises(InsufficientPrivilege):
            async with db.in_tenant(other) as tx:
                await tx.execute(
                    "INSERT INTO df.agent_result_watermarks VALUES($1,$2,1)", tenant, bytes(32)
                )
        assert await _new(db, other, user, old_turn) == "r1"
        # Real competing transactions: cap and unique monotonic numbering.
        turn = uuid4()
        codes = await asyncio.gather(*(_new(db, tenant, user, turn) for _ in range(22)))
        assert set(codes) == {None, *(f"r{i}" for i in range(1, 21))}
        assert codes.count(None) == 2
        async with db.in_tenant(tenant) as tx:
            await tx.execute("DELETE FROM df.agent_results WHERE turn_id=$1", turn)
        assert await _new(db, tenant, user, turn) is None
        # A rollback must roll back both the result and its counter.
        rollback = uuid4()
        with pytest.raises(RuntimeError):
            async with db.in_tenant(tenant) as tx:
                assert await register_result(tx, tenant, user, rollback, "SELECT 1", (), ()) == "r1"
                raise RuntimeError("synthetic audit failure")
        assert await _new(db, tenant, user, rollback) == "r1"

    run(with_db(ns_empty_db, verify))


@pytest.mark.security
@pytest.mark.req("11:11-10")
def test_server_cleanup_initial_sweep_preserves_watermarks(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        a, b = await new_tenant(db), await new_tenant(db)
        user, turn = uuid4(), uuid4()
        async with db.in_tenant(a) as tx:
            await _old_insert(tx, a, user, turn, "r1", expired=True)
        async with db.in_tenant(b) as tx:
            await _old_insert(tx, b, user, turn, "r1")
        stop = asyncio.Event()
        task = asyncio.create_task(cleanup_expired_results(db, stop))
        try:
            async with asyncio.timeout(10):
                while True:
                    async with db.in_tenant(a) as tx:
                        if await tx.fetchval("SELECT count(*) FROM df.agent_results") == 0:
                            break
                    await asyncio.sleep(0.01)
        finally:
            stop.set()
            await task
        assert await _new(db, a, user, turn) == "r2"
        async with db.in_tenant(b) as tx:
            assert await tx.fetchval("SELECT count(*) FROM df.agent_results") == 1

    run(with_db(migrated_db, body))
