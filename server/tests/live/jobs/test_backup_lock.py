"""Retention respects the global backup advisory lock on real synthetic PG."""

from __future__ import annotations

import pytest

from datafoundation.jobs import maintenance
from datafoundation.store import Database, backup
from tests.live.jobs.support import db_clock, make_due, row, settings_for
from tests.live.jobs.test_maintenance_live import jobs_of, worker
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_tenant

pytestmark = pytest.mark.live


@pytest.mark.req("14:14-24")
def test_retention_skips_while_backup_lock_held(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.zens_used_jti (tenant_id,jti,purpose,exp)
                   VALUES ($1,gen_random_uuid(),'action',clock_timestamp()-interval '2 minutes')""",
                tenant,
            )
        clock = await db_clock(db)
        await maintenance.ensure_periodic(db, clock)
        (job,) = await jobs_of(db, tenant, "retention_cleanup")
        await make_due(db, tenant, job["id"])
        # Backup holds session-exclusive lock on a separate real connection.
        async with backup._locked(settings_for(migrated_db), db):
            await worker(db, migrated_db, clock).run_until_idle()
        done = await row(db, tenant, job["id"])
        assert done["status"] == "done"
        assert "backup_in_progress" in str(done["result"])
        async with db.in_tenant(tenant) as tx:
            assert await tx.fetchval("SELECT count(*) FROM df.zens_used_jti") == 1

    run(with_db(migrated_db, body))
