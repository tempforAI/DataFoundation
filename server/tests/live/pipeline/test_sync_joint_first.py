"""Actual synthetic full PostgreSQL source to reserved native DuckLake, no publication."""

from __future__ import annotations

import ipaddress
import json
import os
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote
from uuid import UUID, uuid4

import pytest

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import postgres, postgres_attach, postgres_guard, service
from datafoundation.connect.discovery import register_discovery
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.engine import worker_postgres
from datafoundation.engine.lake_mount import (
    initialize_reserved_local_lake,
    open_reserved_local_lake,
    open_reserved_readonly_worker_lake,
)
from datafoundation.engine.lake_sync_append import LakeAppendInvalid, LakeAppendUncertain
from datafoundation.engine.lake_sync_initial_verify import verify_initial_snapshot
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.jobs.queue import claim, enqueue
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.pipeline.sync_admission import (
    SyncAdmissionInvalid,
    prepare_initial_sync_read,
)
from datafoundation.pipeline.sync_initial_publication import prepare_initial_publication_shape
from datafoundation.pipeline.sync_initial_run import run_reserved_initial_full
from datafoundation.pipeline.sync_reader import read_initial_sync_source
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Database
from datafoundation.store.lake_catalog import LakeCatalogIdentity
from datafoundation.store.lake_prepare import prepare_local_lake
from datafoundation.store.lake_provision import provision_local_catalog
from datafoundation.tenancy.principal import resolve_session
from tests.live.connect.test_postgres_probe import target  # noqa: F401
from tests.live.engine.test_lake_native_mount import _spec
from tests.live.store.test_lake_provision_live import _drop_roles, _logging_policy
from tests.support.env import base_env, random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_actual_reserved_initial_source_to_native(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],  # noqa: F811
    migrated_db: MetaDb,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    original, password, policy, _, _ = target
    ca_path = os.environ.get("DF_TEST_TLS_CA")
    if not ca_path:
        if os.environ.get("DF_TEST_GATE") == "1":
            pytest.fail("synthetic TLS CA missing")
        pytest.skip("synthetic TLS CA missing")
    config = original.model_copy(
        update={
            "host": "df-source.test.invalid",
            "sslmode": "verify-full",
            "sslrootcert_pem": Path(ca_path).read_text(),
        }
    )

    async def synthetic_pin(_policy: EgressPolicy, host: str, port: int) -> PinnedTarget:
        assert host == config.host and port == config.port
        return PinnedTarget(host, ipaddress.ip_address("127.0.0.1"), port)

    for module in (postgres, service, postgres_attach, postgres_guard):
        monkeypatch.setattr(module, "pin_target", synthetic_pin)
    settings = load_settings(
        base_env(
            db_url=migrated_db.app_dsn
            + "?sslmode=verify-full&sslrootcert="
            + quote(ca_path, safe=""),
            admin_url=migrated_db.owner_dsn,
            DF_MASTER_KEY=random_key(),
            DF_TIER="2",
            DF_JOBS_EMBEDDED="false",
            DF_WORKER_CONCURRENCY="1",
            DF_ENGINE_MEMORY_BUDGET="1024MiB",
        ),
        Role.WORKER,
        phase=2,
    )

    settings = replace(settings, values={**settings.values, "DF_DATA_DIR": str(tmp_path)})
    # Explicit synthetic finite cgroup fixture. Native production continues
    # to require actual measured deployment resources.
    monkeypatch.setattr(worker_postgres, "measured_memory_limit_bytes", lambda: 2048 * 1024 * 1024)
    worker = WorkerSnapshotSettings.from_settings(
        settings,
        Path(os.environ["DF_TEST_ENGINE_EXT_DIR"]),
        container_limit_mib=2048,
    )

    identities: list[LakeCatalogIdentity] = []

    async def body(db: Database) -> None:
        await initialize_source_epoch(db, settings.master_key)
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        for area in (tmp_path / "files" / str(tenant), tmp_path / "tmp" / "worker" / str(tenant)):
            area.mkdir(parents=True, mode=0o700)
        for area_name in ("lake", "files"):
            (tmp_path / area_name / str(tenant)).mkdir(parents=True, mode=0o700, exist_ok=True)
        async with db.in_tenant(tenant) as tx:
            await tx.execute("UPDATE df.tenants SET lake_enabled=true WHERE id=$1", tenant)
        await _logging_policy(migrated_db)
        identity = LakeCatalogIdentity(UUID(str(tenant)))
        provision = await provision_local_catalog(
            migrated_db.owner_secret,
            runtime_db=db,
            master_key=settings.master_key,
            tenant_id=tenant,
            explicit_operator_request=True,
        )
        assert provision.status == "provisioning"
        identities.append(identity)
        prepared_lake = await prepare_local_lake(
            db, settings, tenant, intent="initialize", reserved_native_test=True
        )
        await initialize_reserved_local_lake(
            _spec(tmp_path, worker.extension_dir, tenant), prepared_lake
        )
        # Explicit historical synthetic fixture, never product active capability.
        await migrated_db.owner_fetch(
            "UPDATE df.tenant_lake_catalogs SET status='active',provisioned_at=clock_timestamp() "
            "WHERE tenant_id=$1 RETURNING tenant_id",
            tenant,
        )
        prepared_lake = await prepare_local_lake(
            db, settings, tenant, intent="open", reserved_native_test=True
        )
        async with open_reserved_local_lake(
            _spec(tmp_path, worker.extension_dir, tenant), prepared_lake
        ) as con:
            con.execute("CREATE SCHEMA lake.raw")
        other = await new_tenant(db)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
            )
            await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        actor = await resolve_session(db, owner.token)
        svc = service.SourceService(db, settings.master_key, policy)
        source = await svc.create(
            actor,
            DatabaseSource(
                "orders",
                "Synthetic orders",
                "postgresql",
                config,
                max_concurrency=2,
                query_timeout_seconds=10,
            ),
            password,
        )
        assert (await svc.test(actor, source.id)).ok
        await svc.enable(actor, source.id)
        jobs = Registry()
        register_discovery(jobs, settings)
        entry = jobs.get("source_discovery")
        assert entry is not None
        discovery = await claim(db, ("source_discovery",), 2, "synthetic-sync-discovery")
        assert discovery is not None
        result = await entry.handler(JobContext(db, discovery, SYSTEM_CLOCK))
        assert result is not None and result["truncated"] is False
        dataset, id_column, amount_column, sync_id, run_id = (uuid4() for _ in range(5))
        async with db.in_tenant(tenant) as tx:
            identity = json.loads(
                await tx.fetchval(
                    "SELECT native_identity::text FROM df.source_objects "
                    "WHERE discovery_id=$1 AND object_name='orders'",
                    UUID(discovery.payload["discovery_id"]),
                )
            )
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,origin,
                    source_id,physical,owner_id)
                VALUES($1,$2,'orders','orders','federated','table',$3,$4::jsonb,$5)""",
                dataset,
                tenant,
                source.id,
                json.dumps(
                    {
                        "schema": "public",
                        "table": "orders",
                        "config_version": 1,
                        "discovery_id": discovery.payload["discovery_id"],
                        "native_identity": identity,
                    }
                ),
                owner.user_id,
            )
            for idx, (cid, name, logical, dtype) in enumerate(
                (
                    (id_column, "id", "integer", "INTEGER"),
                    (amount_column, "amount", "decimal(12,2)", "DECIMAL(12,2)"),
                ),
                1,
            ):
                await tx.execute(
                    """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                    source_column,logical_type,engine_type,sensitivity)
                    VALUES($1,$2,$3,$4,$5,$5,$6,$7,'public')""",
                    cid,
                    tenant,
                    dataset,
                    idx,
                    name,
                    logical,
                    dtype,
                )
            await tx.execute(
                """INSERT INTO df.syncs(id,tenant_id,name,source_dataset_id,target_name,mode,
                    columns,cursor_spec,schedule,owner_id,chunk_rows)
                    VALUES($1,$2,'Synthetic sync',$3,'raw_orders',$5,'"*"',
                           $6::jsonb,'{"type":"manual"}',$4,10000)""",
                sync_id,
                tenant,
                dataset,
                owner.user_id,
                "full",
                None,
            )
            job_id = await enqueue(
                tx,
                tenant_id=tenant,
                kind="sync_run",
                target_id=sync_id,
                payload={"run_id": str(run_id)},
                idempotency_key=f"synthetic-sync:{run_id}",
            )
            assert job_id is not None
            await tx.execute(
                """INSERT INTO df.sync_runs(id,tenant_id,sync_id,trigger,status,mode,job_id)
                    VALUES($1,$2,$3,'manual','running',$5,$4)""",
                run_id,
                tenant,
                sync_id,
                job_id,
                "full",
            )
        claimed = await claim(db, ("sync_run",), 2, "synthetic-sync-reader")
        assert claimed is not None and claimed.id == job_id
        ctx = JobContext(db, claimed, SYSTEM_CLOCK)
        prepared = await prepare_initial_sync_read(ctx, settings)
        assert prepared.definition.source_id == dataset and prepared.binding.source == source.id
        assert prepared.names == ("id", "amount") and prepared.plan.max_rows == 10_000
        assert not prepared.plan.visible_relations and not any(prepared.plan.output_masks)
        read = await read_initial_sync_source(ctx, settings, worker, prepared)
        expected = ((1, Decimal("12.99")), (2, Decimal("22.99")))
        assert tuple(sorted(read.rows, key=lambda row: str(row[0]))) == expected
        assert read.retained_bytes > 0 and read.admission == prepared
        assert not (tmp_path / "tmp" / "worker" / str(tenant) / str(job_id)).exists()
        # The guarded PG source context has actually closed before opening
        # the distinct reserved lake. The fixture owns this private directory.
        spec = worker.task(tenant, job_id, preload=("postgres", "ducklake"))
        spill = tmp_path / "tmp" / "worker" / str(tenant) / str(job_id)
        spill.mkdir(mode=0o700)
        outcome = await run_reserved_initial_full(ctx, settings, spec, read)
        assert outcome.witness.commit.current_rows == 2
        assert outcome.witness.target.dataset_id == outcome.started.target_dataset_id
        async with db.in_tenant(tenant) as tx:
            assert (
                await tx.fetchval(
                    "SELECT count(*) FROM df.sync_initial_attempts WHERE id=$1", outcome.started.id
                )
                == 1
            )
            assert (
                await tx.fetchval(
                    "SELECT count(*) FROM df.datasets WHERE id=$1",
                    outcome.started.target_dataset_id,
                )
                == 0
            )
            assert (
                await tx.fetchval("SELECT status FROM df.sync_runs WHERE id=$1", run_id)
                == "running"
            )
            assert (
                await tx.fetchval("SELECT status FROM df.df_jobs WHERE id=$1", job_id) == "running"
            )
        async with db.in_tenant(other) as tx:
            assert await tx.fetchval("SELECT count(*) FROM df.sync_initial_attempts") == 0
        with pytest.raises(SyncAdmissionInvalid, match="sync_initial_started"):
            await run_reserved_initial_full(ctx, settings, spec, read)
        check = await prepare_local_lake(
            db, settings, tenant, intent="open", reserved_native_test=True
        )
        async with open_reserved_readonly_worker_lake(
            _spec(tmp_path, worker.extension_dir, tenant), check
        ) as con:
            observed = verify_initial_snapshot(
                con,
                outcome.witness,
                read.admission.definition,
                sync_id=UUID(str(sync_id)),
            )
            assert observed.rows == 2 and observed.file_count >= 0 and observed.file_bytes >= 0
            assert observed.snapshot_time.utcoffset() is not None
            # Actual scoped metadata current, not client-supplied source column facts.
            fresh = await prepare_initial_sync_read(ctx, settings)
            async with db.in_tenant(tenant) as tx:
                current = await load_snapshot_tx(
                    tx, tenant, owner.user_id, "web", dataset_ids=frozenset({dataset})
                )
            assert len(current.datasets) == 1
            publication = prepare_initial_publication_shape(
                outcome.started, observed, fresh, current.datasets[0]
            )
            assert (
                publication.row_count == 2 and publication.actual_file_bytes == observed.file_bytes
            )
            assert publication.target_id == outcome.started.target_dataset_id
            assert tuple(c.name for c in publication.columns) == (
                "id",
                "amount",
                "_df_loaded_at",
                "_df_run_id",
            )
            assert tuple(c.source_column_id for c in publication.columns) == (
                id_column,
                amount_column,
                None,
                None,
            )
            assert all(c.is_system and c.sensitivity == "secret" for c in publication.columns[-2:])
            altered = replace(
                current.datasets[0],
                columns=tuple(
                    replace(c, mask_fn="mask_null") if c.id == amount_column else c
                    for c in current.datasets[0].columns
                ),
            )
            with pytest.raises(SyncAdmissionInvalid):
                prepare_initial_publication_shape(outcome.started, observed, fresh, altered)

            with pytest.raises(LakeAppendUncertain):
                verify_initial_snapshot(
                    con,
                    replace(outcome.witness, snapshot_id=outcome.witness.snapshot_id - 1),
                    read.admission.definition,
                    sync_id=UUID(str(sync_id)),
                )
            with pytest.raises(LakeAppendInvalid):
                verify_initial_snapshot(
                    con,
                    outcome.witness,
                    replace(read.admission.definition, target_name="other"),
                    sync_id=UUID(str(sync_id)),
                )
            assert con.execute(
                "SELECT id,amount,_df_run_id FROM lake.raw.raw_orders ORDER BY id"
            ).fetchall() == [
                (1, Decimal("12.99"), run_id),
                (2, Decimal("22.99"), run_id),
            ]
            assert con.execute(
                "SELECT max(snapshot_id) FROM ducklake_snapshots('lake')"
            ).fetchone() == (outcome.witness.snapshot_id,)
            assert con.execute(
                "SELECT schema_id,table_id,table_uuid FROM ducklake_table_info('lake') "
                "WHERE table_name='raw_orders'"
            ).fetchall() == [
                (
                    outcome.witness.target.schema_id,
                    outcome.witness.target.table_id,
                    outcome.witness.target.table_uuid,
                )
            ]
        # No terminal, registration, activation, recovery or caller-supplied SQL.

    try:
        run(with_db(migrated_db, body))
    finally:
        if identities:
            run(_drop_roles(migrated_db, *identities))
