"""Unrun real synthetic PG lock fixture; no destructive/native work."""

from uuid import uuid4

import asyncpg
import pytest

from datafoundation.store import Tx
from datafoundation.store.lake_maintenance_contract import (
    LockRow,
    MaintenanceContract,
    MaintenanceLockInvalid,
    ResolvedKey,
    Step,
    compare_maintenance_locks,
    destructive_maintenance_unavailable,
)
from datafoundation.store.lake_write_lock import AdvisoryBigintTag, PhysicalLockSession
from datafoundation.store.selfcheck import check_admin_connection
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import meta_cluster, migrated_db  # noqa: F401

pytestmark = [pytest.mark.live, pytest.mark.security]


async def _identity(tx: Tx) -> PhysicalLockSession:
    row = await tx.fetchrow(
        """SELECT datid::bigint AS db_oid,pid,backend_start
             FROM pg_catalog.pg_stat_activity WHERE pid=pg_backend_pid()"""
    )
    assert row is not None
    return PhysicalLockSession(row["db_oid"], row["pid"], row["backend_start"])


async def _rows(tx: Tx, session: PhysicalLockSession) -> tuple[LockRow, ...]:
    rows = await tx.fetch(
        """SELECT l.classid::bigint AS class_id,l.objid::bigint AS object_id,
                  l.objsubid AS object_sub_id,l.locktype,l.mode,l.granted
             FROM pg_catalog.pg_locks l
            WHERE l.pid=pg_backend_pid() AND l.locktype='advisory'
              AND l.database=$1::bigint::oid""",
        session.database_oid,
    )
    return tuple(
        LockRow(
            session,
            r["class_id"],
            r["object_id"],
            r["object_sub_id"],
            r["locktype"],
            r["mode"],
            r["granted"],
        )
        for r in rows
    )


def test_actual_global_tenant_table_shape_and_ordinary_writer_independence(
    request: pytest.FixtureRequest,
) -> None:
    meta: MetaDb = request.getfixturevalue("migrated_db")

    async def body() -> None:
        a = await asyncpg.connect(meta.owner_dsn)
        b = await asyncpg.connect(meta.owner_dsn)
        c = await asyncpg.connect(meta.owner_dsn)
        try:
            maint, backup, writer = Tx(a), Tx(b), Tx(c)
            for tx in (maint, backup, writer):
                await check_admin_connection(tx)
            tenant, other = uuid4(), uuid4()
            contract = MaintenanceContract(tenant, Step.COMPACT, "raw", "synthetic")
            physical = await _identity(maint)
            assert await _rows(maint, physical) == ()
            keys = tuple(
                [
                    ResolvedKey(
                        req,
                        AdvisoryBigintTag(
                            await maint.fetchval(
                                "SELECT df.advisory_key($1)",
                                req.name,
                            )
                        ),
                    )
                    for req in contract.required_order
                ]
            )
            # Confirm exact existing backup.py hash namespace, not local hash.
            global_key = keys[0].tag.key
            assert global_key == await backup.fetchval(
                "SELECT pg_catalog.hashtextextended('df_backup',0)"
            )
            assert (
                await maint.fetchval(
                    "SELECT pg_try_advisory_lock_shared($1::bigint)",
                    global_key,
                )
                is True
            )
            assert (
                await backup.fetchval(
                    "SELECT pg_try_advisory_lock($1::bigint)",
                    global_key,
                )
                is False
            )
            for resolved in keys[1:]:
                assert (
                    await maint.fetchval(
                        "SELECT pg_try_advisory_lock($1::bigint)",
                        resolved.tag.key,
                    )
                    is True
                )
            assert (
                await writer.fetchval(
                    "SELECT pg_try_advisory_lock_shared($1::bigint)",
                    keys[1].tag.key,
                )
                is False
            )
            # Different tenant independently eligible, without global shared
            # pickup by an ordinary immutable-writer admission.
            other_key = await writer.fetchval("SELECT df.advisory_key($1)", f"lake_maint:{other}")
            assert (
                await writer.fetchval(
                    "SELECT pg_try_advisory_lock_shared($1::bigint)",
                    other_key,
                )
                is True
            )
            result = compare_maintenance_locks(
                contract, physical, keys, await _rows(maint, physical)
            )
            assert result.exact_shape and not result.approval_issued
            # Real session closure releases locks; backup now gains exclusive.
            await a.close()
            assert (
                await backup.fetchval(
                    "SELECT pg_try_advisory_lock($1::bigint)",
                    global_key,
                )
                is True
            )
            # Same tenant ordinary immutable writer does not claim global
            # backup lock; verify lock topology only, not actual data writing.
            assert (
                await writer.fetchval(
                    "SELECT pg_try_advisory_lock_shared($1::bigint)",
                    keys[1].tag.key,
                )
                is True
            )
            with pytest.raises(MaintenanceLockInvalid):
                destructive_maintenance_unavailable()
        finally:
            for conn in (a, b, c):
                await conn.close()

    run(body())
