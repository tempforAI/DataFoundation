"""Real reserved native read-only quality snapshot and terminal component.

No production source reader/sync registry, route or downstream scheduler. The
synthetic current run metadata is written only from the actual P203 native
FullWitness after actual committed data, never fabricated aggregate counts.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from datafoundation.config import Secret
from datafoundation.engine.factory import SnapshotSpec
from datafoundation.engine.lake_mount import (
    initialize_reserved_local_lake,
    open_reserved_local_lake,
    open_reserved_readonly_worker_lake,
)
from datafoundation.engine.lake_quality import read_reserved_quality
from datafoundation.engine.lake_sync_append import capture_unique_raw_target
from datafoundation.engine.lake_sync_full import replace_reserved_full
from datafoundation.jobs import queue
from datafoundation.pipeline.quality_binding import prepare_quality
from datafoundation.pipeline.quality_result import QualityInvalid
from datafoundation.pipeline.quality_run import _persist_counted, run_reserved_quality
from datafoundation.store import Database
from datafoundation.store.errors import StoreError
from datafoundation.store.lake_catalog import LakeCatalogIdentity
from datafoundation.store.lake_prepare import prepare_local_lake
from datafoundation.store.lake_provision import provision_local_catalog
from tests.live.engine.test_lake_native_mount import _settings, _spec
from tests.live.pipeline.test_quality_binding import _claim
from tests.live.store.test_lake_provision_live import _drop_roles, _logging_policy, _seed
from tests.pipeline.test_sync_definition import ENTRY, PRINCIPAL, define
from tests.support.env import random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import meta_cluster, migrated_db, with_db  # noqa: F401
from tests.support.tenants import new_member

pytestmark = [pytest.mark.live, pytest.mark.security]


def _job_spec(root: Path, extensions: Path, job: queue.Job) -> SnapshotSpec:
    (root / "tmp" / "worker" / str(job.tenant_id) / str(job.id)).mkdir(parents=True, mode=0o700)
    return SnapshotSpec(
        root,
        extensions,
        job.tenant_id,
        role="worker",
        job_id=job.id,
        memory_mib=512,
        threads=2,
        temp_quota_mib=128,
        preload=("postgres", "ducklake"),
    )


def test_native_quality_current_identity_actual_aggregate_and_terminal(
    request: pytest.FixtureRequest,
    tmp_path: Path,
) -> None:
    meta: MetaDb = request.getfixturevalue("migrated_db")
    ext = Path(os.environ.get("DF_TEST_ENGINE_EXT_DIR", "/opt/df/duckdb_extensions")).resolve()
    if not ext.is_dir():
        if os.environ.get("DF_TEST_GATE") == "1":
            pytest.fail("locked native lake extension fixture missing")
        pytest.skip("locked native lake extension fixture missing")
    master = Secret(random_key())
    tenant, b, c, dataset, source, source_dataset, sync, sync_run, rule = (
        uuid4() for _ in range(9)
    )
    identity = LakeCatalogIdentity(tenant)
    settings = _settings(meta, master, ca=os.environ.get("DF_TEST_SYNTHETIC_LAKE_CA"))
    for area in ("lake", "files"):
        (tmp_path / area / str(tenant)).mkdir(parents=True, mode=0o700)
    definition = define(
        {"target_name": "quality_rows", "mode": "full"},
        entry=replace(ENTRY, dataset=replace(ENTRY.dataset, tenant_id=tenant)),
        owner=replace(PRINCIPAL, tenant_id=tenant),
    )

    async def body(db: Database) -> None:
        await _logging_policy(meta)
        await _seed(meta, master, tenant, b, c)
        owner = await new_member(db, tenant, identity="owner")
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.org_snapshots(tenant_id,authz_version,timezone,generated_at)
                   VALUES($1,1,'UTC',clock_timestamp())""",
                tenant,
            )
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp() "
                "WHERE id=$1",
                tenant,
            )
        try:
            provisioned = await provision_local_catalog(
                meta.owner_secret,
                runtime_db=db,
                master_key=master,
                tenant_id=tenant,
                explicit_operator_request=True,
            )
            assert provisioned.status == "provisioning"
            prepared = await prepare_local_lake(
                db, settings, tenant, intent="initialize", reserved_native_test=True
            )
            await initialize_reserved_local_lake(_spec(tmp_path, ext, tenant), prepared)
            await meta.owner_fetch(
                "UPDATE df.tenant_lake_catalogs SET status='active',"
                "provisioned_at=clock_timestamp() WHERE tenant_id=$1 RETURNING tenant_id",
                tenant,
            )
            prepared = await prepare_local_lake(
                db, settings, tenant, intent="open", reserved_native_test=True
            )
            async with open_reserved_local_lake(_spec(tmp_path, ext, tenant), prepared) as con:
                con.execute("CREATE SCHEMA lake.raw")
                con.execute(
                    "CREATE TABLE lake.raw.quality_rows(id BIGINT,amount DECIMAL(12,2),"
                    "_df_loaded_at TIMESTAMPTZ,_df_run_id UUID)"
                )
                target = capture_unique_raw_target(
                    con, tenant_id=tenant, dataset_id=dataset, name="quality_rows"
                )
                witness = replace_reserved_full(
                    con,
                    target,
                    definition,
                    ((1, Decimal("2.00")), (2, Decimal("-1.00"))),
                    sync_id=sync,
                    run_id=sync_run,
                    eof=True,
                )
                assert witness is not None and witness.commit.current_rows == 2
            # This is a synthetic registration/metadata boundary, not a
            # deployed source reader or sync worker. The exact IDs and pin
            # derive only from actual initial native target and commit above.
            physical = {
                "native_identity": {
                    "schema_id": target.schema_id,
                    "table_id": target.table_id,
                    "table_uuid": str(target.table_uuid),
                }
            }
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """INSERT INTO df.sources(id,tenant_id,key,name,type,max_concurrency,owner_id)
                       VALUES($1,$2,'fixture','fixture','postgresql',1,$3)""",
                    source,
                    tenant,
                    owner.user_id,
                )
                await tx.execute(
                    """INSERT INTO df.datasets(id,tenant_id,space,name,kind,origin,
                                           source_id,owner_id)
                       VALUES($1,$2,'fixture','source_rows','federated','table',$3,$4)""",
                    source_dataset,
                    tenant,
                    source,
                    owner.user_id,
                )
                await tx.execute(
                    """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id,
                                physical,last_snapshot_id)
                       VALUES($1,$2,'raw','quality_rows','lake','ducklake','sync',$3,$4::jsonb,$5)""",
                    dataset,
                    tenant,
                    owner.user_id,
                    json.dumps(physical),
                    witness.snapshot_id,
                )
                for ordinal, name, logical, engine in (
                    (1, "id", "integer", "BIGINT"),
                    (2, "amount", "decimal(12,2)", "DECIMAL(12,2)"),
                ):
                    await tx.execute(
                        """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                                   logical_type,engine_type,sensitivity)
                           VALUES($1,$2,$3,$4,$5,$6,$7,'public')""",
                        uuid4(),
                        tenant,
                        dataset,
                        ordinal,
                        name,
                        logical,
                        engine,
                    )
                await tx.execute(
                    """INSERT INTO df.syncs(id,tenant_id,name,source_dataset_id,target_name,
                               target_dataset_id,mode,schedule,owner_id,last_run_id)
                       VALUES($1,$2,'fixture',$3,'quality_rows',$4,'full',
                              '{"type":"manual"}',$5,$6)""",
                    sync,
                    tenant,
                    source_dataset,
                    dataset,
                    owner.user_id,
                    sync_run,
                )
                await tx.execute(
                    """INSERT INTO df.sync_runs(id,tenant_id,sync_id,trigger,status,mode,
                               snapshot_ids,rows_read,rows_inserted,finished_at)
                       VALUES($1,$2,$3,'manual','succeeded','full',ARRAY[$4]::bigint[],$5,$5,
                              clock_timestamp())""",
                    sync_run,
                    tenant,
                    sync,
                    witness.snapshot_id,
                    witness.commit.current_rows,
                )
                await tx.execute(
                    """INSERT INTO df.quality_rules(id,tenant_id,dataset_id,name,type,params,
                               severity,run_on,owner_id)
                       VALUES($1,$2,$3,'check amount','range','{"column":"amount","min":0}',
                              'block','manual',$4)""",
                    rule,
                    tenant,
                    dataset,
                    owner.user_id,
                )

            async def status(result_id: UUID) -> tuple[object, ...]:
                async with db.in_tenant(tenant) as tx:
                    row = await tx.fetchrow(
                        """SELECT q.status,q.violations,q.total,q.snapshot_id,
                                  q.source_identity_sha256 IS NOT NULL AS verified,
                                  j.status AS job_status
                           FROM df.quality_results q JOIN df.df_jobs j ON j.id=q.job_id
                           WHERE q.id=$1""",
                        result_id,
                    )
                    assert row is not None
                    return tuple(row.values())

            failing = await _claim(db, tenant, dataset, rule, owner.user_id)
            result_id = await run_reserved_quality(
                db, settings, _job_spec(tmp_path, ext, failing), failing
            )
            assert await status(result_id) == ("fail", 1, 2, witness.snapshot_id, True, "done")
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """UPDATE df.quality_rules SET type='not_null',params='{"column":"amount"}',
                               updated_at=clock_timestamp() WHERE id=$1""",
                    rule,
                )
            passing = await _claim(db, tenant, dataset, rule, owner.user_id)
            result_id = await run_reserved_quality(
                db, settings, _job_spec(tmp_path, ext, passing), passing
            )
            assert await status(result_id) == ("pass", 0, 2, witness.snapshot_id, True, "done")

            # A genuinely different persisted UUID (even same shape and
            # snapshot) may not be rebound from native name lookup.
            wrong = {"native_identity": {**physical["native_identity"], "table_uuid": str(uuid4())}}
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.datasets SET physical=$2::jsonb,updated_at=clock_timestamp() "
                    "WHERE id=$1",
                    dataset,
                    json.dumps(wrong),
                )
            stale_identity = await _claim(db, tenant, dataset, rule, owner.user_id)
            result_id = await run_reserved_quality(
                db, settings, _job_spec(tmp_path, ext, stale_identity), stale_identity
            )
            assert await status(result_id) == (
                "error",
                None,
                None,
                witness.snapshot_id,
                False,
                "failed",
            )
            # Explicit test restoration only, never automatic production rebind.
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.datasets SET physical=$2::jsonb,updated_at=clock_timestamp() "
                    "WHERE id=$1",
                    dataset,
                    json.dumps(physical),
                )
            raced = await _claim(db, tenant, dataset, rule, owner.user_id)
            before = await prepare_quality(db, raced)
            material = await prepare_local_lake(
                db, settings, tenant, intent="open", reserved_native_test=True
            )
            async with open_reserved_readonly_worker_lake(
                _job_spec(tmp_path, ext, raced), material
            ) as con:
                evidence = await read_reserved_quality(con, before)
                assert evidence.result.status == "pass" and evidence.result.total == 2
            # Actual owner revocation after the real native aggregate and
            # successful close, before terminal transaction: no PASS persists.
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.org_members SET identity='member' WHERE id=$1", owner.user_id
                )
                await tx.execute(
                    "UPDATE df.tenants SET policy_version=policy_version+1 WHERE id=$1", tenant
                )
            with pytest.raises(QualityInvalid):
                await _persist_counted(db, raced, before, evidence)
            async with db.in_tenant(tenant) as tx:
                assert await tx.fetchval("SELECT count(*) FROM df.quality_results") == 3
                assert (
                    await tx.fetchval("SELECT quality_status FROM df.datasets WHERE id=$1", dataset)
                    == "unknown"
                )
                await tx.execute(
                    "UPDATE df.org_members SET identity='owner' WHERE id=$1", owner.user_id
                )
                await tx.execute(
                    "UPDATE df.tenants SET policy_version=policy_version+1 WHERE id=$1", tenant
                )

            terminal = await _claim(db, tenant, dataset, rule, owner.user_id)
            before = await prepare_quality(db, terminal)
            material = await prepare_local_lake(
                db, settings, tenant, intent="open", reserved_native_test=True
            )
            async with open_reserved_readonly_worker_lake(
                _job_spec(tmp_path, ext, terminal), material
            ) as con:
                evidence = await read_reserved_quality(con, before)
            await meta.super_execute(
                "ALTER TABLE df.df_jobs ADD CONSTRAINT test_quality_native_terminal "
                "CHECK(kind<>'quality_check' OR status<>'done') NOT VALID"
            )
            try:
                with pytest.raises(StoreError):
                    await _persist_counted(db, terminal, before, evidence)
                async with db.in_tenant(tenant) as tx:
                    assert await tx.fetchval("SELECT count(*) FROM df.quality_results") == 3
                    assert (
                        await tx.fetchval("SELECT status FROM df.df_jobs WHERE id=$1", terminal.id)
                        == "running"
                    )
            finally:
                await meta.super_execute(
                    "ALTER TABLE df.df_jobs DROP CONSTRAINT test_quality_native_terminal"
                )
            assert await status(await _persist_counted(db, terminal, before, evidence)) == (
                "pass",
                0,
                2,
                witness.snapshot_id,
                True,
                "done",
            )
            # A new native commit not yet reflected in metadata is not allowed
            # to masquerade as current on the stale pinned metadata snapshot.
            material = await prepare_local_lake(
                db, settings, tenant, intent="open", reserved_native_test=True
            )
            async with open_reserved_local_lake(_spec(tmp_path, ext, tenant), material) as con:
                current = replace_reserved_full(
                    con,
                    target,
                    definition,
                    ((3, Decimal("3.00")),),
                    sync_id=sync,
                    run_id=uuid4(),
                    eof=True,
                )
                assert current is not None and current.snapshot_id != witness.snapshot_id
            stale_pin = await _claim(db, tenant, dataset, rule, owner.user_id)
            result_id = await run_reserved_quality(
                db, settings, _job_spec(tmp_path, ext, stale_pin), stale_pin
            )
            assert await status(result_id) == (
                "error",
                None,
                None,
                witness.snapshot_id,
                False,
                "failed",
            )
        finally:
            await _drop_roles(meta, identity)

    run(with_db(meta, body))
