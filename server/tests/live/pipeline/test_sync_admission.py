"""Actual synthetic PostgreSQL source metadata, queue, owner and gateway admission."""

from __future__ import annotations

import ipaddress
import json
import os
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import asyncpg
import pytest

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import postgres, postgres_attach, postgres_guard, service
from datafoundation.connect.discovery import register_discovery
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.engine import worker_postgres
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.jobs.errors import LeaseLost
from datafoundation.jobs.queue import cancel, claim, enqueue
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.pipeline.sync_admission import (
    SyncAdmissionInvalid,
    prepare_initial_sync_read,
    verify_initial_sync_read,
)
from datafoundation.pipeline.sync_initial_attempt import record_initial_full_start
from datafoundation.pipeline.sync_reader import read_initial_sync_source
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.live.connect.test_postgres_probe import target  # noqa: F401
from tests.support.env import base_env, random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


@pytest.mark.parametrize("mode", ["incremental", "full"])
def test_initial_sync_metadata_admission_current_lease_acl_and_source(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],  # noqa: F811
    migrated_db: MetaDb,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    live_dsn: Callable[[str], str],
    mode: str,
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
            db_url=migrated_db.app_dsn,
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

    async def body(db: Database) -> None:
        await initialize_source_epoch(db, settings.master_key)
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        for area in (tmp_path / "files" / str(tenant), tmp_path / "tmp" / "worker" / str(tenant)):
            area.mkdir(parents=True, mode=0o700)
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
                mode,
                '{"column":"id","initial_value":0}' if mode == "incremental" else None,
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
                mode,
            )
        claimed = await claim(db, ("sync_run",), 2, "synthetic-sync-reader")
        assert claimed is not None and claimed.id == job_id
        ctx = JobContext(db, claimed, SYSTEM_CLOCK)
        prepared = await prepare_initial_sync_read(ctx, settings)
        assert prepared.definition.source_id == dataset and prepared.binding.source == source.id
        assert prepared.names == ("id", "amount") and prepared.plan.max_rows == 10_000
        assert not prepared.plan.visible_relations and not any(prepared.plan.output_masks)
        await verify_initial_sync_read(ctx, settings, prepared)
        read = await read_initial_sync_source(ctx, settings, worker, prepared)
        expected = ((1, Decimal("12.99")), (2, Decimal("22.99")))
        if mode == "incremental":
            assert read.rows == expected
        else:
            assert tuple(sorted(read.rows, key=lambda row: str(row[0]))) == expected
        assert read.retained_bytes > 0 and read.admission == prepared
        assert not (tmp_path / "tmp" / "worker" / str(tenant) / str(job_id)).exists()
        if mode == "full":
            start = await record_initial_full_start(ctx, settings, read)
            assert start.input_rows == 2 and start.target_dataset_id != dataset
            async with db.in_tenant(tenant) as tx:
                actual = await tx.fetchrow(
                    "SELECT target_dataset_id,input_rows,job_attempt "
                    "FROM df.sync_initial_attempts WHERE id=$1",
                    start.id,
                )
                assert actual is not None and actual["target_dataset_id"] == start.target_dataset_id
                assert actual["input_rows"] == 2 and actual["job_attempt"] == claimed.attempts
                assert (
                    await tx.fetchval(
                        "SELECT has_table_privilege(current_user,'df.sync_initial_attempts',"
                        "'UPDATE,DELETE,TRUNCATE')"
                    )
                    is False
                )
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.datasets WHERE id=$1", start.target_dataset_id
                    )
                    == 0
                )
            async with db.in_tenant(other) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.sync_initial_attempts WHERE id=$1", start.id
                    )
                    == 0
                )
            with pytest.raises(SyncAdmissionInvalid, match="sync_initial_started"):
                await record_initial_full_start(ctx, settings, read)
        # The real source has one row beyond the fixed authorized cap, so a
        # subsequent complete read must refuse, never return a partial batch.
        admin = await asyncpg.connect(live_dsn("pg16"), database=config.database)
        try:
            await admin.execute(
                "INSERT INTO public.orders SELECT i,1.00,'synthetic' "
                "FROM generate_series(3,10003) g(i)"
            )
            with pytest.raises(SyncAdmissionInvalid, match="source_too_large"):
                await read_initial_sync_source(ctx, settings, worker, prepared)
            await admin.execute("DELETE FROM public.orders WHERE id>2")
        finally:
            await admin.close()
        # A cached cursor is not a true native snapshot witness.
        async with db.in_tenant(tenant) as tx:
            await tx.execute("UPDATE df.syncs SET cursor_value='1' WHERE id=$1", sync_id)
        with pytest.raises(SyncAdmissionInvalid):
            await verify_initial_sync_read(ctx, settings, prepared)
        async with db.in_tenant(tenant) as tx:
            await tx.execute("UPDATE df.syncs SET cursor_value=NULL WHERE id=$1", sync_id)
            await tx.execute(
                "UPDATE df.dataset_columns SET sensitivity_pending=true WHERE id=$1", amount_column
            )
        with pytest.raises(SyncAdmissionInvalid):
            await verify_initial_sync_read(ctx, settings, prepared)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.dataset_columns SET sensitivity_pending=false WHERE id=$1", amount_column
            )
            await tx.execute(
                "UPDATE df.org_members SET status='disabled' WHERE id=$1", owner.user_id
            )
        with pytest.raises(SyncAdmissionInvalid):
            await verify_initial_sync_read(ctx, settings, prepared)
        async with db.in_tenant(tenant) as tx:
            await tx.execute("UPDATE df.org_members SET status='active' WHERE id=$1", owner.user_id)
        bogus = JobContext(db, replace(claimed, tenant_id=other), SYSTEM_CLOCK)
        with pytest.raises(LeaseLost):
            await prepare_initial_sync_read(bogus, settings)
        async with db.in_tenant(tenant) as tx:
            assert await cancel(tx, job_id)
        with pytest.raises(LeaseLost):
            await verify_initial_sync_read(ctx, settings, prepared)

    run(with_db(migrated_db, body))
