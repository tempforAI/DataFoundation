"""Actual reserved initial writer C close receipt; no native write or publication."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote
from uuid import UUID, uuid4

import asyncpg
import pytest

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import postgres, postgres_attach, postgres_guard, service
from datafoundation.connect.discovery import register_discovery
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.engine import lake_mount, worker_postgres
from datafoundation.engine.lake_mount import (
    _open_reserved_initial_writer_lake,
    initialize_reserved_local_lake,
    open_reserved_local_lake,
)
from datafoundation.engine.lake_writer_lifecycle import Disposition, ReservedInitialWriterLifecycle
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.engine.worker import await_owned_thread
from datafoundation.jobs.queue import claim, enqueue
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.pipeline.raw_initial_writer_plan import (
    bind_committed_initial_start,
    build_raw_initial_writer_plan,
)
from datafoundation.pipeline.sync_admission import (
    SyncAdmissionInvalid,
    prepare_initial_sync_read,
    verify_initial_sync_read,
)
from datafoundation.pipeline.sync_initial_attempt import record_initial_full_start
from datafoundation.pipeline.sync_initial_run import _check_started
from datafoundation.pipeline.sync_reader import read_initial_sync_source
from datafoundation.store import Database
from datafoundation.store.lake_catalog import LakeCatalogIdentity
from datafoundation.store.lake_prepare import prepare_local_lake
from datafoundation.store.lake_provision import provision_local_catalog
from datafoundation.store.lake_write_session import acquire_reserved_raw_sync_lock
from datafoundation.tenancy.principal import resolve_session
from tests.live.connect.test_postgres_probe import target  # noqa: F401
from tests.live.engine.test_lake_native_mount import _spec
from tests.live.store.test_lake_provision_live import _drop_roles, _logging_policy
from tests.support.env import base_env, random_key
from tests.support.metadb import MetaDb, run
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_actual_reserved_initial_writer_c_close_receipt(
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
            DF_DB_POOL_SIZE="2",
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
            source_native_identity = json.loads(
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
                        "native_identity": source_native_identity,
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
        # Actual source EOF and physical cleanup have completed. The new
        # writer C path must own its own spill, never a pre-existing job path.
        spec = worker.task(tenant, job_id, preload=("postgres", "ducklake"))
        spill = tmp_path / "tmp" / "worker" / str(tenant) / str(job_id)
        assert not spill.exists()
        plan = build_raw_initial_writer_plan(ctx, settings, spec, read)
        await verify_initial_sync_read(ctx, settings, read.admission)
        lock = await acquire_reserved_raw_sync_lock(db, settings, plan.key, plan.lease, timeout_s=5)
        lifecycle: ReservedInitialWriterLifecycle | None = None
        peer = await asyncpg.connect(migrated_db.app_dsn)
        monitor = await asyncpg.connect(migrated_db.super_dsn)
        try:
            await lock.assert_current()
            started = await record_initial_full_start(ctx, settings, read)
            await _check_started(ctx, started)
            await verify_initial_sync_read(ctx, settings, read.admission)
            lifecycle = ReservedInitialWriterLifecycle(bind_committed_initial_start(plan, started))
            raw_session = lock._session
            tag = lock._tag
            assert raw_session is not None and tag is not None
            assert await peer.fetchval("SELECT df.advisory_key($1)", plan.key.name) == tag.key
            assert await peer.fetchval("SELECT pg_try_advisory_lock($1::bigint)", tag.key) is False

            ca_paths: list[Path] = []
            actual_create = lake_mount._PrivateCA.create

            def observe_create(pem: bytes) -> lake_mount._PrivateCA:
                actual = actual_create(pem)
                ca_paths.append(actual.path)
                assert actual.path.is_file()
                assert actual.path.stat().st_mode & 0o777 == 0o600
                return actual

            monkeypatch.setattr(lake_mount._PrivateCA, "create", observe_create)
            prepared_lake = await prepare_local_lake(
                db, settings, tenant, intent="open", reserved_native_test=True
            )
            async with _open_reserved_initial_writer_lake(spec, prepared_lake, lifecycle) as con:
                assert spill.is_dir() and spill.stat().st_mode & 0o777 == 0o700
                assert ca_paths and all(path.is_file() for path in ca_paths)
                nonce = lifecycle._native_application
                assert nonce is not None and lifecycle._mount_close is None
                native_sessions = await monitor.fetchrow(
                    """SELECT count(*) AS n,coalesce(bool_and(
                       a.usename=$2 AND a.datname=current_database()
                       AND s.ssl AND s.version IN ('TLSv1.2','TLSv1.3')),false) AS valid
                       FROM pg_catalog.pg_stat_activity a JOIN pg_catalog.pg_stat_ssl s
                       ON s.pid=a.pid WHERE a.application_name=$1""",
                    nonce,
                    identity.db_role,
                )
                assert native_sessions and 1 <= native_sessions["n"] <= 2
                assert native_sessions["valid"] is True
                await lock.assert_current()
                # Real fixed native metadata observation only. No initial
                # writer invocation, DDL, DML, or commit witness.
                assert await await_owned_thread(
                    lambda: con.execute(
                        "SELECT count(*) FROM duckdb_tables() "
                        "WHERE database_name='lake' AND table_name='raw_orders'"
                    ).fetchone()
                ) == (0,)
                assert (
                    await peer.fetchval("SELECT pg_try_advisory_lock($1::bigint)", tag.key) is False
                )
                assert not lifecycle._invoked and lifecycle._witness is None
            receipt = lifecycle._mount_close
            assert receipt is not None
            assert receipt.owner_token is lifecycle._owner_token
            assert receipt.attempt_id == started.id and receipt.native_application == nonce
            assert (
                await monitor.fetchval(
                    "SELECT count(*) FROM pg_catalog.pg_stat_activity WHERE application_name=$1",
                    nonce,
                )
                == 0
            )
            assert prepared_lake._closed
            assert ca_paths and all(not path.exists() for path in ca_paths)
            assert not spill.exists()
            await lock.assert_current()
            assert await peer.fetchval("SELECT pg_try_advisory_lock($1::bigint)", tag.key) is False
            assert not lifecycle._invoked and lifecycle._witness is None
            # Actual C receipt does not authorize control release or publication.
            # The fixture never invoked a native writer; after actual native
            # close it can explicitly clean the unused control component.
            # No typed control-close producer exists: do NOT invent its receipt.
            assert lifecycle._control_close is None
            assert lifecycle.disposition is Disposition.KEEP_CHARGED_CLOSE_UNCONFIRMED
            await lock.close_unused()
            assert (
                await peer.fetchval(
                    "SELECT count(*) FROM pg_catalog.pg_stat_activity "
                    "WHERE pid=$1 AND backend_start=$2",
                    raw_session.pid,
                    raw_session.backend_started_at,
                )
                == 0
            )
            assert await peer.fetchval("SELECT pg_try_advisory_lock($1::bigint)", tag.key) is True
            assert await peer.fetchval("SELECT pg_advisory_unlock($1::bigint)", tag.key) is True
            assert lifecycle._control_close is None
            assert lifecycle.disposition is Disposition.KEEP_CHARGED_CLOSE_UNCONFIRMED
            # Actual append-only journal remains unresolved. No fabricated
            # target dataset, run/job terminal, or native writer retry.
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.sync_initial_attempts WHERE id=$1", started.id
                    )
                    == 1
                )
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.datasets WHERE id=$1", started.target_dataset_id
                    )
                    == 0
                )
                assert (
                    await tx.fetchval("SELECT status FROM df.sync_runs WHERE id=$1", run_id)
                    == "running"
                )
                assert (
                    await tx.fetchval("SELECT status FROM df.df_jobs WHERE id=$1", job_id)
                    == "running"
                )
            async with db.in_tenant(other) as tx:
                assert await tx.fetchval("SELECT count(*) FROM df.sync_initial_attempts") == 0
            with pytest.raises(SyncAdmissionInvalid, match="sync_initial_started"):
                await record_initial_full_start(ctx, settings, read)
        finally:
            # Test-only cleanup. If actual C receipt is missing, do not
            # return the raw control slot by pretending native close.
            if lifecycle is None or lifecycle._mount_close is not None:
                await lock.close_unused()
            await peer.close()
            await monitor.close()

    async def bounded_fixture() -> None:
        db = await Database.open(migrated_db.app_secret, max_size=2, application_name="df-test")
        try:
            await body(db)
        finally:
            try:
                async with asyncio.timeout(4):
                    await db.close()
            except TimeoutError:
                db.terminate()
                pytest.fail(
                    "synthetic receipt fixture pool teardown timed out; cleanup unconfirmed"
                )

    try:
        run(bounded_fixture())
    finally:
        if identities:
            run(_drop_roles(migrated_db, *identities))
