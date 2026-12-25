"""Actual append-only start migration; old runs are not new native proofs."""

from uuid import uuid4

import pytest

from datafoundation.store import Database, migrate
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import meta_cluster, ns_empty_db, with_db  # noqa: F401

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_forward_0021_preserves_existing_sync_and_run(request: pytest.FixtureRequest) -> None:
    meta: MetaDb = request.getfixturevalue("ns_empty_db")
    files = [m for m in migrate.load_migrations() if m.version <= "0021_sync_initial_attempt"]
    assert files[-2].version == "0020_lake_provision_attempt"
    assert files[-1].version == "0021_sync_initial_attempt"
    tenant, source, dataset, owner, sync, run_id = (uuid4() for _ in range(6))

    async def seed(db: Database) -> None:
        # Seed real metadata on the prior schema, not an actual external source.
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.sources(id,tenant_id,key,name,type,max_concurrency,owner_id)
                   VALUES($1,$2,'orders','Synthetic historical source','postgresql',2,$3)""",
                source,
                tenant,
                owner,
            )
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,origin,source_id,owner_id)
                   VALUES($1,$2,'orders','orders','federated','table',$3,$4)""",
                dataset,
                tenant,
                source,
                owner,
            )
            await tx.execute(
                """INSERT INTO df.syncs(id,tenant_id,name,source_dataset_id,target_name,mode,
                       schedule,owner_id)
                   VALUES($1,$2,'Historical sync',$3,'raw_orders','full','{"type":"manual"}',$4)""",
                sync,
                tenant,
                dataset,
                owner,
            )
            await tx.execute(
                """INSERT INTO df.sync_runs(id,tenant_id,sync_id,trigger,status,mode,
                       rows_read,rows_inserted,snapshot_ids,chunks_done)
                   VALUES($1,$2,$3,'manual','succeeded','full',3,3,ARRAY[7::bigint],1)""",
                run_id,
                tenant,
                sync,
            )

    async def body() -> None:
        await migrate.migrate(meta.owner_secret, "synthetic-before", files=files[:-1])
        # Tenant creation remains a real owner-side fixture action.
        await meta.owner_fetch("INSERT INTO df.tenants(id) VALUES($1) RETURNING id", tenant)
        await with_db(meta, seed)
        before = await meta.owner_fetch("SELECT * FROM df.sync_runs WHERE id=$1", run_id)
        ledger_before = await meta.owner_fetch(
            "SELECT version,sha256,applied_at FROM df.df_schema_migrations ORDER BY version"
        )
        result = await migrate.migrate(meta.owner_secret, "synthetic-after", files=files)
        assert result.applied == ("0021_sync_initial_attempt",)
        assert await meta.owner_fetch("SELECT * FROM df.sync_runs WHERE id=$1", run_id) == before
        assert (
            await meta.owner_fetch(
                "SELECT version,sha256,applied_at FROM df.df_schema_migrations "
                "WHERE version<='0020_lake_provision_attempt' ORDER BY version"
            )
        ) == ledger_before
        assert (await meta.owner_fetch("SELECT count(*) AS n FROM df.sync_initial_attempts"))[0][
            "n"
        ] == 0
        again = await migrate.migrate(meta.owner_secret, "synthetic-again", files=files)
        assert again.applied == ()

    run(body())
