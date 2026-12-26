"""Forward-only reserved receipt migration; old intents are not receipts."""

from uuid import uuid4

import pytest

from datafoundation.store import Database, migrate
from datafoundation.store.errors import CheckViolation
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import meta_cluster, ns_empty_db, with_db  # noqa: F401

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_forward_0022_preserves_old_attempt_and_no_receipt(
    request: pytest.FixtureRequest,
) -> None:
    meta: MetaDb = request.getfixturevalue("ns_empty_db")
    files = [
        m for m in migrate.load_migrations() if m.version <= "0022_initial_publication_receipt"
    ]
    assert files[-2].version == "0021_sync_initial_attempt"
    assert files[-1].version == "0022_initial_publication_receipt"
    tenant, source, dataset, owner, sync, run_id, job, attempt, target = (uuid4() for _ in range(9))

    async def seed(db: Database) -> None:
        # An old synthetic metadata intent, not a real native publication.
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.sources(id,tenant_id,key,name,type,max_concurrency,owner_id)
                   VALUES($1,$2,'old_source','Old synthetic source','postgresql',2,$3)""",
                source,
                tenant,
                owner,
            )
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,origin,source_id,owner_id)
                   VALUES($1,$2,'old_source','orders','federated','table',$3,$4)""",
                dataset,
                tenant,
                source,
                owner,
            )
            await tx.execute(
                """INSERT INTO df.syncs(id,tenant_id,name,source_dataset_id,target_name,mode,
                       schedule,owner_id)
                   VALUES($1,$2,'Old sync',$3,'old_orders','full','{"type":"manual"}',$4)""",
                sync,
                tenant,
                dataset,
                owner,
            )
            await tx.execute(
                """INSERT INTO df.df_jobs(id,tenant_id,kind,target_id,payload,idempotency_key)
                   VALUES($1,$2,'sync_run',$3,jsonb_build_object('run_id',$4::uuid::text),$5)""",
                job,
                tenant,
                sync,
                run_id,
                f"old-receipt-fixture:{job}",
            )
            await tx.execute(
                """INSERT INTO df.sync_runs(id,tenant_id,sync_id,trigger,status,mode,job_id)
                   VALUES($1,$2,$3,'manual','queued','full',$4)""",
                run_id,
                tenant,
                sync,
                job,
            )
            await tx.execute(
                """INSERT INTO df.sync_initial_attempts(
                       id,tenant_id,sync_id,run_id,job_id,job_attempt,owner_id,
                       source_dataset_id,target_dataset_id,target_name,sync_updated_at,
                       dataset_updated_at,definition_sha256,source_generation_sha256,
                       source_config_version,policy_version,org_authz_version,epoch_generation,
                       epoch_active,input_rows,retained_bytes)
                   VALUES($1,$2,$3,$4,$5,1,$6,$7,$8,'old_orders',clock_timestamp(),
                          clock_timestamp(),repeat('a',64),repeat('b',64),1,0,0,0,1,0,0)""",
                attempt,
                tenant,
                sync,
                run_id,
                job,
                owner,
                dataset,
                target,
            )

    async def refuse_old_intent(db: Database) -> None:
        with pytest.raises(CheckViolation):
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """INSERT INTO df.sync_initial_publication_receipts(
                           tenant_id,attempt_id,audit_id,native_schema_id,native_table_id,
                           native_table_uuid,snapshot_id,snapshot_time,row_count,file_count,
                           file_bytes,publication_digest)
                       VALUES($1,$2,$3,1,1,$4,1,clock_timestamp(),0,0,0,repeat('c',64))""",
                    tenant,
                    attempt,
                    uuid4(),
                    uuid4(),
                )
        async with db.in_tenant(tenant) as tx:
            assert (
                await tx.fetchval("SELECT count(*) FROM df.sync_initial_publication_receipts") == 0
            )
            assert await tx.fetchval("SELECT count(*) FROM df.sync_initial_attempts") == 1

    async def body() -> None:
        await migrate.migrate(meta.owner_secret, "synthetic-before", files=files[:-1])
        await meta.owner_fetch("INSERT INTO df.tenants(id) VALUES($1) RETURNING id", tenant)
        await with_db(meta, seed)
        before = await meta.owner_fetch(
            "SELECT * FROM df.sync_initial_attempts WHERE id=$1", attempt
        )
        runs = await meta.owner_fetch("SELECT * FROM df.sync_runs WHERE id=$1", run_id)
        ledger = await meta.owner_fetch(
            "SELECT version,sha256,applied_at FROM df.df_schema_migrations ORDER BY version"
        )
        report = await migrate.migrate(meta.owner_secret, "synthetic-after", files=files)
        assert report.applied == ("0022_initial_publication_receipt",)
        assert (
            await meta.owner_fetch("SELECT * FROM df.sync_initial_attempts WHERE id=$1", attempt)
            == before
        )
        assert await meta.owner_fetch("SELECT * FROM df.sync_runs WHERE id=$1", run_id) == runs
        assert (
            await meta.owner_fetch(
                """SELECT version,sha256,applied_at FROM df.df_schema_migrations
               WHERE version<='0021_sync_initial_attempt' ORDER BY version"""
            )
            == ledger
        )
        permissions = await meta.owner_fetch(
            """SELECT c.relrowsecurity,
                      has_table_privilege('df_app',c.oid,'SELECT') AS can_select,
                      has_table_privilege('df_app',c.oid,'INSERT') AS can_insert,
                      has_table_privilege('df_app',c.oid,
                        'UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER') AS can_mutate
               FROM pg_class c WHERE c.oid='df.sync_initial_publication_receipts'::regclass"""
        )
        assert len(permissions) == 1
        assert tuple(permissions[0].values()) == (True, True, True, False)
        await with_db(meta, refuse_old_intent)
        again = await migrate.migrate(meta.owner_secret, "synthetic-again", files=files)
        assert again.applied == ()

    run(body())
