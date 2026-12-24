"""Actual PG backup exclusion, 24h files/30d metadata retention and tenant paths."""

from __future__ import annotations

import os
import time
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from datafoundation.gateway.exports.files import Artifact, write_csv
from datafoundation.gateway.exports.retention import cleanup_exports
from datafoundation.jobs.queue import enqueue
from datafoundation.store import Database
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant

pytestmark = pytest.mark.live


@pytest.mark.security
@pytest.mark.req("15:V-27")
def test_real_export_retention_shared_lock_and_tenant_scope(
    migrated_db: MetaDb, tmp_path: Path
) -> None:
    async def body(db: Database) -> None:
        tenant, other = await new_tenant(db), await new_tenant(db)
        member = await new_member(db, tenant, identity="owner")
        old = write_csv(tmp_path, tenant, ["id"], [(1,)])
        recent = write_csv(tmp_path, tenant, ["id"], [(2,)])
        other_file = write_csv(tmp_path, other, ["id"], [(3,)])
        tampered = write_csv(tmp_path, tenant, ["id"], [(4,)])
        orphan = write_csv(tmp_path, tenant, ["id"], [(5,)])
        old_epoch = time.time() - 2 * 86400
        os.utime(tmp_path / orphan.relative, (old_epoch, old_epoch))
        path = tmp_path / tampered.relative
        path.chmod(0o600)
        path.write_bytes(b"tampered")
        path.chmod(0o400)

        async def add(artifact: Artifact | None, age_days: int, status: str = "succeeded") -> UUID:
            eid = uuid4()
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """INSERT INTO df.exports(id,tenant_id,requested_by,kind,format,spec,status,
                    file_path,file_sha256,byte_size,row_count,finished_at)
                    VALUES($1,$2,$3,'query','csv','{}',$4,$5,$6,$7,$8,
                    clock_timestamp()-make_interval(days=>$9))""",
                    eid,
                    tenant,
                    member.user_id,
                    status,
                    artifact.relative if artifact else None,
                    artifact.sha256 if artifact else None,
                    artifact.bytes if artifact else None,
                    artifact.rows if artifact else None,
                    age_days,
                )
            return eid

        old_id = await add(old, 2)
        recent_id = await add(recent, 0)
        wrong_id = await add(other_file, 2)
        tampered_id = await add(tampered, 2)
        expired_row = await add(None, 31, "failed")
        canceled_export, missing_export = uuid4(), uuid4()
        async with db.in_tenant(tenant) as tx:
            job = await enqueue(
                tx,
                tenant_id=tenant,
                kind="export_run",
                idempotency_key=f"synthetic:{canceled_export}",
                target_id=canceled_export,
            )
            assert job is not None
            await tx.execute(
                "UPDATE df.df_jobs SET status='canceled',finished_at=clock_timestamp() WHERE id=$1",
                job,
            )
            await tx.execute(
                """INSERT INTO df.exports(id,tenant_id,requested_by,kind,format,spec,status,job_id)
                VALUES($1,$2,$3,'query','csv','{}','queued',$4)""",
                canceled_export,
                tenant,
                member.user_id,
                job,
            )
            await tx.execute(
                """INSERT INTO df.exports(id,tenant_id,requested_by,kind,format,spec,
                    status,created_at)
                VALUES($1,$2,$3,'query','csv','{}','running',
                    clock_timestamp()-interval '2 days')""",
                missing_export,
                tenant,
                member.user_id,
            )
        async with db.platform() as lock:
            await lock.fetchval("SELECT pg_advisory_xact_lock(df.advisory_key('df_backup'))")
            async with db.in_tenant(tenant) as tx:
                assert (await cleanup_exports(tx, tmp_path, tenant))["skipped"] == 1
                assert (tmp_path / old.relative).is_file()
        async with db.in_tenant(tenant) as tx:
            outcome = await cleanup_exports(tx, tmp_path, tenant)
            assert outcome == {
                "deleted": 1,
                "rows": 1,
                "failed": 2,
                "orphan": 1,
                "reconciled": 2,
                "skipped": 0,
            }
            assert await tx.fetchval(
                "SELECT file_deleted_at IS NOT NULL FROM df.exports WHERE id=$1", old_id
            )
            assert not await tx.fetchval(
                "SELECT EXISTS(SELECT 1 FROM df.exports WHERE id=$1)", expired_row
            )
            assert (
                await tx.fetchval("SELECT status FROM df.exports WHERE id=$1", canceled_export)
                == "canceled"
            )
            assert (
                await tx.fetchval("SELECT status FROM df.exports WHERE id=$1", missing_export)
                == "failed"
            )
            for eid in (recent_id, wrong_id, tampered_id):
                assert await tx.fetchval(
                    "SELECT file_deleted_at IS NULL FROM df.exports WHERE id=$1", eid
                )
        assert not (tmp_path / old.relative).exists()
        assert not (tmp_path / orphan.relative).exists()
        assert all((tmp_path / a.relative).is_file() for a in (recent, other_file, tampered))

    run(with_db(migrated_db, body))
