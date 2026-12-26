"""Actual reserved initial writer C close receipt; no native write or publication."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from threading import Event
from urllib.parse import quote
from uuid import UUID, uuid4

import asyncpg
import duckdb
import pytest

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, Settings, load_settings
from datafoundation.connect import postgres, postgres_attach, postgres_guard, service
from datafoundation.connect.discovery import register_discovery
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.postgres_attach import PreparedPostgres
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.engine import factory, lake_mount, lake_sync_initial, worker_postgres
from datafoundation.engine.factory import EngineUnavailable, SnapshotSpec
from datafoundation.engine.lake_mount import (
    _NativeLake,
    _open_reserved_initial_publication_reader,
    _open_reserved_initial_writer_lake,
    initialize_reserved_local_lake,
    open_reserved_local_lake,
    open_reserved_readonly_worker_lake,
)
from datafoundation.engine.lake_path import LakePathWitness
from datafoundation.engine.lake_sync_append import LakeTarget, capture_unique_raw_target
from datafoundation.engine.lake_sync_initial import InitialFullWitness, create_initial_full
from datafoundation.engine.lake_sync_initial_verify import verify_initial_snapshot
from datafoundation.engine.lake_writer_lifecycle import (
    Disposition,
    InitialWriterUnconfirmed,
    ReservedInitialWriterLifecycle,
)
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.engine.worker import await_owned_thread
from datafoundation.jobs.queue import claim, enqueue
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.pipeline import sync_initial_owned
from datafoundation.pipeline.lake_writer_control import (
    BoundRawWriterControl,
    bind_reserved_raw_writer_control,
    close_bound_raw_writer_control,
)
from datafoundation.pipeline.raw_initial_writer_plan import (
    bind_committed_initial_start,
    build_raw_initial_writer_plan,
)
from datafoundation.pipeline.sync_admission import (
    SyncAdmissionInvalid,
    prepare_initial_sync_read,
    verify_initial_sync_read,
)
from datafoundation.pipeline.sync_definition import SyncDefinition
from datafoundation.pipeline.sync_initial_attempt import record_initial_full_start
from datafoundation.pipeline.sync_initial_run import _check_started
from datafoundation.pipeline.sync_owned_continuation import (
    _ISSUED,
    _claim_owned_continuation,
    _issue_owned_continuation,
)
from datafoundation.pipeline.sync_reader import read_initial_sync_source
from datafoundation.store import Database
from datafoundation.store.key_epoch import canary_name
from datafoundation.store.lake_catalog import LakeCatalogIdentity
from datafoundation.store.lake_prepare import (
    Intent,
    LakeMountMaterial,
    PreparedLakeCatalog,
    prepare_local_lake,
)
from datafoundation.store.lake_provision import provision_local_catalog
from datafoundation.store.lake_write_lock import LakeWriteLockUnavailable
from datafoundation.store.lake_write_session import (
    DedicatedRawWriterLock,
    LakeWriteLockBusy,
    acquire_reserved_raw_sync_lock,
)
from datafoundation.store.sealing import CANARY_PLAINTEXT, platform_aad, seal
from datafoundation.tenancy.principal import resolve_session
from tests.live.connect.test_postgres_probe import target  # noqa: F401
from tests.live.engine.test_lake_native_mount import _spec
from tests.live.store.test_lake_provision_live import _drop_roles, _logging_policy
from tests.support.env import base_env, random_key
from tests.support.metadb import MetaDb, run
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


@pytest.mark.parametrize(
    "owned_case",
    [
        "receipt",
        "owned_success",
        "owned_lease_loss",
        "owned_late_commit",
        "owned_busy_never_opened",
        "owned_spill_never_opened",
    ],
)
def test_actual_reserved_initial_writer_c_close_receipt(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],  # noqa: F811
    migrated_db: MetaDb,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    owned_case: str,
) -> None:
    owned_writer = owned_case != "receipt"
    # Not in the normal parametrization. This deliberately quarantines real
    # process-local charges and must ONLY be called from the explicit isolated
    # one-test probe. Never run it in the ordinary zero-skip live gate.
    isolated_post_take = owned_case == "owned_post_take_unknown"
    if isolated_post_take and os.environ.get("DF_TEST_POST_TAKE_ISOLATED") != "1":
        pytest.fail("post-take proof requires its own test process and disposable PostgreSQL")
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
        if owned_writer:
            # Synthetic owner explicitly establishes actual stable epoch 1
            # before source admission; the old receipt-only proof stays legacy.
            canary = seal(settings.master_key, CANARY_PLAINTEXT, platform_aad(canary_name(1), 1), 1)
            rows = await migrated_db.owner_fetch(
                """INSERT INTO df.key_epoch_canaries
                   (kek_id,version,wrapped_dek,dek_nonce,nonce,ciphertext)
                   VALUES(1,1,$1,$2,$3,$4) RETURNING kek_id""",
                canary.wrapped_dek,
                canary.dek_nonce,
                canary.nonce,
                canary.ciphertext,
            )
            assert len(rows) == 1
            rows = await migrated_db.owner_fetch(
                """UPDATE df.key_epoch_state SET phase='stable',active_kek_id=1,generation=2
                   WHERE singleton=true AND phase='legacy_unverified'
                     AND generation=1 RETURNING generation"""
            )
            assert len(rows) == 1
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
        if owned_writer:
            assert read.admission.credential_epoch.phase == "stable"
            bindings: list[BoundRawWriterControl] = []
            owned_peer = await asyncpg.connect(migrated_db.app_dsn)
            owned_monitor = await asyncpg.connect(migrated_db.super_dsn)
            owned_ca_paths: list[Path] = []
            actual_bind = bind_reserved_raw_writer_control
            actual_create = lake_mount._PrivateCA.create

            async def observe_binding(
                current_ctx: JobContext,
                current_settings: Settings,
                owned_lifecycle: ReservedInitialWriterLifecycle,
                owned_lock: DedicatedRawWriterLock,
            ) -> BoundRawWriterControl:
                actual = await actual_bind(
                    current_ctx, current_settings, owned_lifecycle, owned_lock
                )
                assert owned_lock._tag is not None and owned_lock._session is not None
                assert (
                    await owned_peer.fetchval(
                        "SELECT pg_try_advisory_lock($1::bigint)", owned_lock._tag.key
                    )
                    is False
                )
                bindings.append(actual)
                return actual

            def observe_writer_ca(pem: bytes) -> lake_mount._PrivateCA:
                actual = actual_create(pem)
                owned_ca_paths.append(actual.path)
                return actual

            try:
                monkeypatch.setattr(
                    sync_initial_owned, "bind_reserved_raw_writer_control", observe_binding
                )
                monkeypatch.setattr(lake_mount._PrivateCA, "create", observe_writer_ca)
                if isolated_post_take:
                    # Actual prepared.take succeeds on synthetic TLS. Disable
                    # login on ONLY this fixture's tenant lake role afterwards;
                    # the original C preflight must really fail authentication.
                    # Never replace a failure with a stub success/close receipt.
                    real_take = PreparedLakeCatalog.take
                    real_attest = lake_mount._attest
                    real_factory = factory.open_locked_snapshot
                    taken: list[PreparedLakeCatalog] = []
                    actual_preflight_failed: list[bool] = []
                    factory_attempts: list[bool] = []
                    assert (
                        await owned_monitor.fetchval(
                            "SELECT rolcanlogin FROM pg_roles WHERE rolname=$1", identity.db_role
                        )
                        is True
                    )

                    async def take_then_disable(actual: PreparedLakeCatalog) -> LakeMountMaterial:
                        material = await real_take(actual)
                        assert actual._taken and not actual._closed
                        assert material.identity == identity and material.sslmode == "verify-full"
                        taken.append(actual)
                        # The only role is the canonical per-test UUID one.
                        await owned_monitor.execute(
                            f'ALTER ROLE "{identity.db_role}" NOLOGIN'  # noqa: S608
                        )
                        assert (
                            await owned_monitor.fetchval(
                                "SELECT rolcanlogin FROM pg_roles WHERE rolname=$1",
                                identity.db_role,
                            )
                            is False
                        )
                        return material

                    async def observe_real_attest(
                        material: LakeMountMaterial,
                        application: str | None,
                        witness: LakePathWitness,
                        *,
                        closed: bool = False,
                    ) -> None:
                        assert application is None and not closed
                        try:
                            # Actual unchanged store peer/TLS preflight.
                            await real_attest(material, application, witness, closed=closed)
                        except EngineUnavailable:
                            actual_preflight_failed.append(True)
                            raise

                    def observe_real_factory(
                        native_spec: SnapshotSpec,
                        *,
                        postgres_mount: PreparedPostgres | None = None,
                        lake_mount: _NativeLake | None = None,
                    ) -> duckdb.DuckDBPyConnection:
                        factory_attempts.append(True)
                        return real_factory(
                            native_spec, postgres_mount=postgres_mount, lake_mount=lake_mount
                        )

                    try:
                        with monkeypatch.context() as loss_patch:
                            loss_patch.setattr(PreparedLakeCatalog, "take", take_then_disable)
                            loss_patch.setattr(lake_mount, "_attest", observe_real_attest)
                            loss_patch.setattr(
                                factory, "open_locked_snapshot", observe_real_factory
                            )
                            with pytest.raises(InitialWriterUnconfirmed):
                                await sync_initial_owned.run_reserved_owned_initial_full(
                                    ctx, settings, spec, read
                                )
                        assert len(taken) == len(bindings) == 1
                        assert actual_preflight_failed == [True] and not factory_attempts
                    finally:
                        # Test-owned role only. Restore login for the separate
                        # actual second-reservation refusal, not to retry writer.
                        await owned_monitor.execute(
                            f'ALTER ROLE "{identity.db_role}" LOGIN'  # noqa: S608
                        )
                    held_bound = bindings[0]
                    held_owner, held_lock = held_bound.owner, held_bound.lock
                    actual_prepared = taken[0]
                    held_start = held_owner._started.started
                    assert actual_prepared._taken
                    assert held_owner._native_application is None
                    assert not held_owner._invoked and held_owner._interrupted
                    assert held_owner._mount_never_opened is None
                    assert held_owner._mount_close is None and held_owner._control_close is None
                    assert held_owner._witness is None and held_owner not in _ISSUED
                    assert held_owner.disposition is Disposition.KEEP_CHARGED_CLOSE_UNCONFIRMED
                    assert len(sync_initial_owned._QUARANTINED_OWNERS) == 1
                    retained = sync_initial_owned._QUARANTINED_OWNERS[0]
                    assert (
                        retained[0] is held_lock
                        and retained[1] is actual_prepared
                        and retained[2] is held_owner
                        and retained[3] is held_bound
                    )
                    assert any(
                        saved is actual_prepared and conn is None
                        for saved, conn, _ in lake_mount._QUARANTINE
                    )
                    assert any(
                        saved_owner is held_owner
                        for saved_owner, _ in lake_mount._WRITER_QUARANTINE
                    )
                    assert held_lock._session is not None and held_lock._tag is not None
                    assert not held_lock._closed
                    assert (
                        await owned_peer.fetchval(
                            "SELECT pg_try_advisory_lock($1::bigint)", held_lock._tag.key
                        )
                        is False
                    )
                    assert (
                        await owned_monitor.fetchval(
                            "SELECT count(*) FROM pg_catalog.pg_stat_activity "
                            "WHERE pid=$1 AND backend_start=$2",
                            held_lock._session.pid,
                            held_lock._session.backend_started_at,
                        )
                        == 1
                    )
                    assert (
                        await owned_monitor.fetchval(
                            "SELECT count(*) FROM pg_catalog.pg_stat_activity "
                            "WHERE usename=$1 AND application_name LIKE 'df-lake-c-%'",
                            identity.db_role,
                        )
                        == 0
                    )
                    # Nominal C cleanup removed its owned spill/CA; no
                    # verified preflight closure exists, so charge stays.
                    assert actual_prepared._closed and actual_prepared._guard is None
                    assert not spill.exists()
                    assert owned_ca_paths and all(not path.exists() for path in owned_ca_paths)
                    with pytest.raises(LakeWriteLockUnavailable):
                        await close_bound_raw_writer_control(held_bound)
                    with pytest.raises(LakeWriteLockUnavailable):
                        await held_lock.close_unused()
                    with pytest.raises(LakeWriteLockBusy):
                        await acquire_reserved_raw_sync_lock(
                            db,
                            settings,
                            held_owner._started.plan.key,
                            held_owner._started.plan.lease,
                            timeout_s=0.5,
                        )
                    # A real fresh managed-reader attempt, not just inspecting
                    # a process semaphore boolean, must refuse the C slot.
                    fresh = await prepare_local_lake(
                        db, settings, tenant, intent="open", reserved_native_test=True
                    )
                    with pytest.raises(EngineUnavailable, match="reservation unavailable"):
                        async with _open_reserved_initial_publication_reader(spec, fresh):
                            pytest.fail("quarantined native reservation was replaced")
                    assert fresh._closed and not fresh._taken
                    # Durable duplicate independent of the occupied raw slot.
                    with pytest.raises(SyncAdmissionInvalid, match="sync_initial_started"):
                        await record_initial_full_start(ctx, settings, read)
                    async with db.in_tenant(tenant) as tx:
                        assert (
                            await tx.fetchval(
                                "SELECT count(*) FROM df.sync_initial_attempts WHERE id=$1",
                                held_start.id,
                            )
                            == 1
                        )
                        assert (
                            await tx.fetchval(
                                "SELECT count(*) FROM df.datasets WHERE id=$1",
                                held_start.target_dataset_id,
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
                        assert (
                            await tx.fetchval("SELECT count(*) FROM df.sync_initial_attempts") == 0
                        )
                    # Independent same-PG observation of actual native
                    # target absence. This is test-superuser-only read of
                    # the fixture's catalog, not a product writer/query path.
                    assert (
                        await owned_monitor.fetchval(
                            "SELECT count(*) FROM "  # noqa: S608
                            f'"{identity.metadata_schema}".ducklake_table'
                            " WHERE table_name='raw_orders'"
                        )
                        == 0
                    )

                    # This explicit isolated probe ends the test-owned pool,
                    # NOT a product release, receipt or native recovery.
                    # The local C/raw charges stay quarantined until process
                    # exit; do not call close_unused, reset or release slots.
                    db.terminate()
                    async with asyncio.timeout(4):
                        while await owned_monitor.fetchval(
                            "SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_stat_activity "
                            "WHERE pid=$1 AND backend_start=$2)",
                            held_lock._session.pid,
                            held_lock._session.backend_started_at,
                        ):
                            await asyncio.sleep(0.05)
                    assert (
                        await owned_peer.fetchval(
                            "SELECT pg_try_advisory_lock($1::bigint)", held_lock._tag.key
                        )
                        is True
                    )
                    assert (
                        await owned_peer.fetchval(
                            "SELECT pg_advisory_unlock($1::bigint)", held_lock._tag.key
                        )
                        is True
                    )
                    assert held_owner._control_close is None and not held_lock._closed
                    assert held_owner.disposition is Disposition.KEEP_CHARGED_CLOSE_UNCONFIRMED
                    print("post_take_unknown_actual_quarantine; test_owned_backend_gone")
                    return
                if owned_case in ("owned_busy_never_opened", "owned_spill_never_opened"):
                    observed_prepared: list[PreparedLakeCatalog] = []

                    async def observe_prepared(
                        runtime: Database,
                        current_settings: Settings,
                        tenant_id: UUID,
                        *,
                        intent: Intent,
                        reserved_native_test: bool = False,
                    ) -> PreparedLakeCatalog:
                        actual = await prepare_local_lake(
                            runtime,
                            current_settings,
                            tenant_id,
                            intent=intent,
                            reserved_native_test=reserved_native_test,
                        )
                        observed_prepared.append(actual)
                        return actual

                    monkeypatch.setattr(sync_initial_owned, "prepare_local_lake", observe_prepared)
                    if owned_case == "owned_busy_never_opened":
                        # A real independent native readonly mount owns C's slot.
                        busy = await prepare_local_lake(
                            db, settings, tenant, intent="open", reserved_native_test=True
                        )
                        async with open_reserved_readonly_worker_lake(
                            _spec(tmp_path, worker.extension_dir, tenant), busy
                        ) as peer_native:
                            assert owned_ca_paths and all(p.exists() for p in owned_ca_paths)
                            assert peer_native.execute(
                                "SELECT count(*) FROM duckdb_databases() "
                                "WHERE database_name='lake' AND readonly"
                            ).fetchone() == (1,)
                            with pytest.raises(InitialWriterUnconfirmed):
                                await sync_initial_owned.run_reserved_owned_initial_full(
                                    ctx, settings, spec, read
                                )
                            assert not spill.exists()
                            assert all(p.exists() for p in owned_ca_paths)
                            assert peer_native.execute(
                                "SELECT count(*) FROM duckdb_databases() "
                                "WHERE database_name='lake' AND readonly"
                            ).fetchone() == (1,)
                        assert all(not p.exists() for p in owned_ca_paths)
                    else:
                        # The actual pre-existing directory is not C's to remove.
                        spill.mkdir(mode=0o700)
                        marker = spill / "synthetic-existing"
                        marker.write_text("keep")
                        inode = spill.stat().st_ino
                        with pytest.raises(InitialWriterUnconfirmed):
                            await sync_initial_owned.run_reserved_owned_initial_full(
                                ctx, settings, spec, read
                            )
                        assert spill.stat().st_ino == inode and marker.read_text() == "keep"
                        assert not owned_ca_paths
                        marker.unlink()
                        spill.rmdir()
                    assert len(bindings) == len(observed_prepared) == 1
                    unopened_bound = bindings[0]
                    unopened_owner = unopened_bound.owner
                    unopened_lock = unopened_bound.lock
                    actual_prepared = observed_prepared[0]
                    assert not actual_prepared._taken and actual_prepared._closed
                    assert actual_prepared._guard is None
                    assert unopened_owner._native_application is None
                    assert not unopened_owner._invoked and unopened_owner._interrupted
                    assert unopened_owner._witness is None and unopened_owner._mount_close is None
                    observation = unopened_owner._mount_never_opened
                    assert observation is not None and unopened_owner._control_close is not None
                    assert observation.owner_token is unopened_owner._owner_token
                    assert observation.entry_token is unopened_owner._c_entry
                    unopened_start = unopened_owner._started.started
                    assert observation.attempt_id == unopened_owner._control_close.attempt_id
                    assert observation.attempt_id == unopened_start.id
                    assert unopened_owner.disposition is Disposition.RECONCILE_STARTED
                    assert unopened_owner not in _ISSUED
                    assert unopened_lock._session is not None and unopened_lock._tag is not None
                    assert (
                        await owned_peer.fetchval(
                            "SELECT count(*) FROM pg_catalog.pg_stat_activity "
                            "WHERE pid=$1 AND backend_start=$2",
                            unopened_lock._session.pid,
                            unopened_lock._session.backend_started_at,
                        )
                        == 0
                    )
                    assert (
                        await owned_peer.fetchval(
                            "SELECT pg_try_advisory_lock($1::bigint)", unopened_lock._tag.key
                        )
                        is True
                    )
                    assert (
                        await owned_peer.fetchval(
                            "SELECT pg_advisory_unlock($1::bigint)", unopened_lock._tag.key
                        )
                        is True
                    )
                    assert unopened_lock._cleanup_facts is None
                    with pytest.raises(LakeWriteLockUnavailable):
                        await close_bound_raw_writer_control(unopened_bound)
                    with pytest.raises(LakeWriteLockUnavailable):
                        await unopened_lock.close_unused()
                    with pytest.raises(InitialWriterUnconfirmed):
                        await sync_initial_owned.run_reserved_owned_initial_full(
                            ctx, settings, spec, read
                        )
                    assert len(bindings) == len(observed_prepared) == 1
                    # A new actual reservation and readonly witness must work.
                    check = await prepare_local_lake(
                        db, settings, tenant, intent="open", reserved_native_test=True
                    )
                    async with open_reserved_readonly_worker_lake(
                        _spec(tmp_path, worker.extension_dir, tenant), check
                    ) as verify_con:
                        assert verify_con.execute(
                            "SELECT count(*) FROM duckdb_tables() WHERE database_name='lake' "
                            "AND table_name='raw_orders'"
                        ).fetchone() == (0,)
                        assert verify_con.execute(
                            "SELECT count(*) FROM ducklake_snapshots('lake') "
                            "WHERE commit_message=?",
                            [f"sync-init:{sync_id}"],
                        ).fetchone() == (0,)
                    async with db.in_tenant(tenant) as tx:
                        assert (
                            await tx.fetchval(
                                "SELECT count(*) FROM df.sync_initial_attempts WHERE id=$1",
                                unopened_start.id,
                            )
                            == 1
                        )
                        assert (
                            await tx.fetchval(
                                "SELECT count(*) FROM df.datasets WHERE id=$1",
                                unopened_start.target_dataset_id,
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
                        assert (
                            await tx.fetchval("SELECT count(*) FROM df.sync_initial_attempts") == 0
                        )
                    return
                if owned_case in ("owned_lease_loss", "owned_late_commit"):
                    late_commit = owned_case == "owned_late_commit"
                    # Separate controlled barriers: before cooperative COMMIT
                    # after actual DML, or after actual COMMIT/capture.
                    entered = Event()
                    release = Event()
                    observed_events: list[Event] = []
                    pre_snapshots: list[int] = []
                    post_snapshots: list[int] = []
                    post_targets: list[LakeTarget] = []
                    actual_insert = lake_sync_initial._insert

                    def observe_writer_begin(
                        native: duckdb.DuckDBPyConnection,
                        definition: SyncDefinition,
                        rows: tuple[tuple[object, ...], ...],
                        *,
                        dataset_id: UUID,
                        sync_id: UUID,
                        run_id: UUID,
                        eof: bool,
                        cancel: Event | None = None,
                    ) -> InitialFullWitness:
                        assert type(cancel) is Event
                        observed_events.append(cancel)
                        snapshot = native.execute(
                            "SELECT max(snapshot_id) FROM ducklake_snapshots('lake')"
                        ).fetchone()
                        assert snapshot is not None and type(snapshot[0]) is int
                        pre_snapshots.append(snapshot[0])
                        return create_initial_full(
                            native,
                            definition,
                            rows,
                            dataset_id=dataset_id,
                            sync_id=sync_id,
                            run_id=run_id,
                            eof=eof,
                            cancel=cancel,
                        )

                    def pause_after_actual_dml(
                        native: duckdb.DuckDBPyConnection,
                        definition: SyncDefinition,
                        rows: tuple[tuple[object, ...], ...],
                        native_run: UUID,
                        signal: Event | None,
                    ) -> None:
                        assert observed_events and signal is observed_events[0]
                        actual_insert(native, definition, rows, native_run, signal)
                        assert native.execute(
                            "SELECT count(*) FROM lake.raw.raw_orders"
                        ).fetchone() == (2,)
                        entered.set()
                        if not release.wait(12):
                            raise RuntimeError("synthetic real DML barrier was not released")

                    def pause_after_actual_commit(
                        native: duckdb.DuckDBPyConnection,
                        *,
                        tenant_id: UUID,
                        dataset_id: UUID,
                        name: str,
                    ) -> LakeTarget:
                        # This fixed capture is only reached after real COMMIT
                        # returned. Capture actual identity and persisted
                        # snapshot; this is not a synthesized FullWitness.
                        target = capture_unique_raw_target(
                            native, tenant_id=tenant_id, dataset_id=dataset_id, name=name
                        )
                        committed = native.execute("FROM lake.last_committed_snapshot()").fetchone()
                        assert committed is not None and type(committed[0]) is int
                        assert committed[0] > pre_snapshots[0]
                        assert native.execute(
                            "SELECT snapshot_id FROM ducklake_snapshots('lake') "
                            "WHERE commit_message=?",
                            [f"sync-init:{sync_id}"],
                        ).fetchall() == [(committed[0],)]
                        assert native.execute(
                            "SELECT count(*) FROM lake.raw.raw_orders"
                        ).fetchone() == (2,)
                        post_targets.append(target)
                        post_snapshots.append(committed[0])
                        entered.set()
                        if not release.wait(12):
                            raise RuntimeError("synthetic real COMMIT barrier was not released")
                        return target

                    with monkeypatch.context() as loss_patch:
                        loss_patch.setattr(
                            sync_initial_owned, "create_initial_full", observe_writer_begin
                        )
                        if late_commit:
                            loss_patch.setattr(
                                lake_sync_initial,
                                "capture_unique_raw_target",
                                pause_after_actual_commit,
                            )
                        else:
                            loss_patch.setattr(lake_sync_initial, "_insert", pause_after_actual_dml)
                        lost_task = asyncio.create_task(
                            sync_initial_owned.run_reserved_owned_initial_full(
                                ctx, settings, spec, read
                            )
                        )
                        try:
                            assert await asyncio.to_thread(entered.wait, 12)
                            assert len(bindings) == 1 and len(observed_events) == 1
                            assert len(post_snapshots) == len(post_targets) == int(late_commit)
                            lost_bound = bindings[0]
                            lost_owner, lost_lock = lost_bound.owner, lost_bound.lock
                            assert lost_owner._native_application is not None
                            lost_nonce = lost_owner._native_application
                            assert lost_lock._tag is not None and lost_lock._session is not None
                            # Actual lease expiry, not a fake signal or a mocked
                            # lock response. The real monitor must see it.
                            assert not ctx.lease_lost.is_set()
                            async with asyncio.timeout(5):
                                async with db.in_tenant(tenant) as tx:
                                    assert (
                                        await tx.execute(
                                            "UPDATE df.df_jobs SET locked_until="
                                            "clock_timestamp()-interval '1 second' "
                                            "WHERE id=$1 AND attempts=$2",
                                            job_id,
                                            claimed.attempts,
                                        )
                                        == "UPDATE 1"
                                    )
                            assert await asyncio.to_thread(observed_events[0].wait, 8)
                            assert lost_owner._interrupted
                            assert not lost_task.done() and not release.is_set()
                            assert lost_owner._mount_close is None
                            assert lost_owner._control_close is None
                            assert (
                                await owned_peer.fetchval(
                                    "SELECT pg_try_advisory_lock($1::bigint)", lost_lock._tag.key
                                )
                                is False
                            )
                            assert (
                                await owned_monitor.fetchval(
                                    "SELECT count(*) FROM pg_catalog.pg_stat_activity "
                                    "WHERE application_name=$1",
                                    lost_nonce,
                                )
                                >= 1
                            )
                            assert (
                                spill.is_dir()
                                and owned_ca_paths
                                and all(p.exists() for p in owned_ca_paths)
                            )
                            release.set()
                            with pytest.raises(InitialWriterUnconfirmed):
                                await lost_task
                        finally:
                            # Release the actual thread even if an assertion
                            # fails, then join the actual owner; no abandoned
                            # native Task and no fabricated cleanup.
                            release.set()
                            await asyncio.gather(lost_task, return_exceptions=True)

                    assert lost_owner._interrupted
                    late_witness = lost_owner._witness
                    if not late_commit:
                        assert late_witness is None
                    elif late_witness is not None:
                        # A real late witness is retained, never authorized
                        # as success. A genuine failed witness remains absent.
                        assert late_witness.snapshot_id == post_snapshots[0]
                        assert late_witness.target == post_targets[0]
                        assert late_witness.commit.current_rows == 2
                    assert lost_owner.disposition is Disposition.RECONCILE_STARTED
                    assert lost_owner not in _ISSUED
                    if late_witness is not None:
                        with pytest.raises(InitialWriterUnconfirmed):
                            _issue_owned_continuation(lost_owner, late_witness)
                    assert (
                        lost_owner._mount_close is not None
                        and lost_owner._control_close is not None
                    )
                    lost_start = lost_owner._started.started
                    if late_commit:
                        assert post_targets[0].dataset_id == lost_start.target_dataset_id
                        assert post_targets[0].tenant_id == tenant
                        assert post_targets[0].name == read.admission.definition.target_name
                    assert lost_owner._mount_close.attempt_id == lost_start.id
                    assert lost_owner._control_close.attempt_id == lost_start.id
                    assert not spill.exists() and all(not p.exists() for p in owned_ca_paths)
                    assert (
                        await owned_monitor.fetchval(
                            "SELECT count(*) FROM pg_catalog.pg_stat_activity "
                            "WHERE application_name=$1",
                            lost_nonce,
                        )
                        == 0
                    )
                    assert (
                        await owned_peer.fetchval(
                            "SELECT count(*) FROM pg_catalog.pg_stat_activity "
                            "WHERE pid=$1 AND backend_start=$2",
                            lost_lock._session.pid,
                            lost_lock._session.backend_started_at,
                        )
                        == 0
                    )
                    assert (
                        await owned_peer.fetchval(
                            "SELECT pg_try_advisory_lock($1::bigint)", lost_lock._tag.key
                        )
                        is True
                    )
                    assert (
                        await owned_peer.fetchval(
                            "SELECT pg_advisory_unlock($1::bigint)", lost_lock._tag.key
                        )
                        is True
                    )

                    # Actual queue reclaims the expired lease. A freshly
                    # authorized complete source read still cannot repeat the
                    # existing durable started attempt or bind another C.
                    reclaimed = await claim(db, ("sync_run",), 2, "synthetic-owned-reclaim")
                    assert reclaimed is not None and reclaimed.id == job_id
                    assert reclaimed.attempts == claimed.attempts + 1
                    reclaim_ctx = JobContext(db, reclaimed, SYSTEM_CLOCK)
                    reclaim_admission = await prepare_initial_sync_read(reclaim_ctx, settings)
                    reclaim_read = await read_initial_sync_source(
                        reclaim_ctx, settings, worker, reclaim_admission
                    )
                    assert tuple(sorted(reclaim_read.rows, key=lambda row: str(row[0]))) == expected
                    with pytest.raises(InitialWriterUnconfirmed):
                        await sync_initial_owned.run_reserved_owned_initial_full(
                            reclaim_ctx, settings, spec, reclaim_read
                        )
                    assert len(bindings) == 1

                    # Actual readonly lake distinguishes the two original
                    # effects. Do not infer rollback from cancellation.
                    lost_check = await prepare_local_lake(
                        db, settings, tenant, intent="open", reserved_native_test=True
                    )
                    async with open_reserved_readonly_worker_lake(
                        _spec(tmp_path, worker.extension_dir, tenant), lost_check
                    ) as lost_con:
                        if late_commit:
                            actual_target = post_targets[0]
                            assert lost_con.execute(
                                "SELECT schema_id,table_id,table_uuid "
                                "FROM ducklake_table_info('lake') WHERE table_name='raw_orders'"
                            ).fetchall() == [
                                (
                                    actual_target.schema_id,
                                    actual_target.table_id,
                                    actual_target.table_uuid,
                                )
                            ]
                            assert lost_con.execute(
                                "SELECT snapshot_id FROM ducklake_snapshots('lake') "
                                "WHERE commit_message=?",
                                [f"sync-init:{sync_id}"],
                            ).fetchall() == [(post_snapshots[0],)]
                            assert lost_con.execute(
                                "SELECT max(snapshot_id) FROM ducklake_snapshots('lake')"
                            ).fetchone() == (post_snapshots[0],)
                            assert lost_con.execute(
                                "SELECT count(*),count(*) FILTER (WHERE _df_run_id=?) "
                                "FROM lake.raw.raw_orders",
                                [run_id],
                            ).fetchone() == (2, 2)
                            assert (
                                tuple(
                                    lost_con.execute(
                                        "SELECT id,amount FROM lake.raw.raw_orders ORDER BY id"
                                    ).fetchall()
                                )
                                == expected
                            )
                            if late_witness is not None:
                                observed = verify_initial_snapshot(
                                    lost_con,
                                    late_witness,
                                    read.admission.definition,
                                    sync_id=UUID(str(sync_id)),
                                )
                                assert observed.rows == 2
                            # Fixed category only; never output IDs/data/keys.
                            print(
                                "owned_late_commit_actual_witness",
                                "retained" if late_witness is not None else "unconfirmed",
                            )
                        else:
                            assert lost_con.execute(
                                "SELECT count(*) FROM duckdb_tables() WHERE database_name='lake' "
                                "AND table_name='raw_orders'"
                            ).fetchone() == (0,)
                            assert lost_con.execute(
                                "SELECT count(*) FROM ducklake_snapshots('lake') "
                                "WHERE commit_message=?",
                                [f"sync-init:{sync_id}"],
                            ).fetchone() == (0,)
                            assert lost_con.execute(
                                "SELECT max(snapshot_id) FROM ducklake_snapshots('lake')"
                            ).fetchone() == (pre_snapshots[0],)
                    async with db.in_tenant(tenant) as tx:
                        assert (
                            await tx.fetchval("SELECT count(*) FROM df.sync_initial_attempts") == 1
                        )
                        assert (
                            await tx.fetchval(
                                "SELECT job_attempt FROM df.sync_initial_attempts WHERE id=$1",
                                lost_start.id,
                            )
                            == claimed.attempts
                        )
                        assert (
                            await tx.fetchval(
                                "SELECT count(*) FROM df.datasets WHERE id=$1",
                                lost_start.target_dataset_id,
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
                        assert (
                            await tx.fetchval("SELECT count(*) FROM df.sync_initial_attempts") == 0
                        )
                    return
                owned_result = await sync_initial_owned.run_reserved_owned_initial_full(
                    ctx, settings, spec, read
                )
                assert len(bindings) == 1
                actual = bindings[0]
                owned_lifecycle, owned_lock = actual.owner, actual.lock
                assert owned_result._owner is owned_lifecycle
                with pytest.raises(InitialWriterUnconfirmed):
                    _claim_owned_continuation(replace(owned_result))
                claimed_start, claimed_witness = _claim_owned_continuation(owned_result)
                assert claimed_start is owned_lifecycle._started
                owned_start = claimed_start.started
                assert owned_lifecycle._invoked and owned_lifecycle._witness is claimed_witness
                with pytest.raises(InitialWriterUnconfirmed):
                    _claim_owned_continuation(owned_result)
                with pytest.raises(InitialWriterUnconfirmed):
                    _issue_owned_continuation(owned_lifecycle, claimed_witness)
                assert owned_lifecycle.disposition is Disposition.INTERNAL_WITNESS_RECHECK_REQUIRED
                assert (
                    owned_lifecycle._mount_close is not None
                    and owned_lifecycle._control_close is not None
                )
                assert owned_lifecycle._mount_close.attempt_id == owned_start.id
                assert owned_lifecycle._control_close.attempt_id == owned_start.id
                assert owned_lifecycle._native_application is not None
                assert owned_lock._session is not None and owned_lock._tag is not None
                assert (
                    await owned_monitor.fetchval(
                        "SELECT count(*) FROM pg_catalog.pg_stat_activity "
                        "WHERE application_name=$1",
                        owned_lifecycle._native_application,
                    )
                    == 0
                )
                assert (
                    await owned_peer.fetchval(
                        "SELECT count(*) FROM pg_catalog.pg_stat_activity "
                        "WHERE pid=$1 AND backend_start=$2",
                        owned_lock._session.pid,
                        owned_lock._session.backend_started_at,
                    )
                    == 0
                )
                assert owned_ca_paths and all(not path.exists() for path in owned_ca_paths)
                assert not spill.exists()
                assert (
                    await owned_peer.fetchval(
                        "SELECT pg_try_advisory_lock($1::bigint)", owned_lock._tag.key
                    )
                    is True
                )
                assert (
                    await owned_peer.fetchval(
                        "SELECT pg_advisory_unlock($1::bigint)", owned_lock._tag.key
                    )
                    is True
                )
                assert claimed_witness.commit.current_rows == 2
                async with db.in_tenant(tenant) as tx:
                    assert (
                        await tx.fetchval(
                            "SELECT count(*) FROM df.sync_initial_attempts WHERE id=$1",
                            owned_start.id,
                        )
                        == 1
                    )
                    assert (
                        await tx.fetchval(
                            "SELECT count(*) FROM df.datasets WHERE id=$1",
                            owned_start.target_dataset_id,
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
                with pytest.raises(InitialWriterUnconfirmed):
                    await sync_initial_owned.run_reserved_owned_initial_full(
                        ctx, settings, spec, read
                    )
                assert len(bindings) == 1
                check = await prepare_local_lake(
                    db, settings, tenant, intent="open", reserved_native_test=True
                )
                async with open_reserved_readonly_worker_lake(
                    _spec(tmp_path, worker.extension_dir, tenant), check
                ) as con:
                    observed = verify_initial_snapshot(
                        con,
                        claimed_witness,
                        read.admission.definition,
                        sync_id=UUID(str(sync_id)),
                    )
                    assert observed.rows == 2
                assert not spill.exists()
            finally:
                await owned_peer.close()
                await owned_monitor.close()
            return
        plan = build_raw_initial_writer_plan(ctx, settings, spec, read)
        await verify_initial_sync_read(ctx, settings, read.admission)
        lock = await acquire_reserved_raw_sync_lock(db, settings, plan.key, plan.lease, timeout_s=5)
        lifecycle: ReservedInitialWriterLifecycle | None = None
        bound: BoundRawWriterControl | None = None
        control_close_attempted = False
        peer = await asyncpg.connect(migrated_db.app_dsn)
        monitor = await asyncpg.connect(migrated_db.super_dsn)
        try:
            await lock.assert_current()
            started = await record_initial_full_start(ctx, settings, read)
            await _check_started(ctx, started)
            await verify_initial_sync_read(ctx, settings, read.admission)
            lifecycle = ReservedInitialWriterLifecycle(bind_committed_initial_start(plan, started))
            bound = await bind_reserved_raw_writer_control(ctx, settings, lifecycle, lock)
            # An actually bound native owner can never use the old unused
            # close, and actual C close receipt is mandatory before control.
            with pytest.raises(LakeWriteLockUnavailable):
                await lock.close_unused()
            with pytest.raises(LakeWriteLockUnavailable):
                await close_bound_raw_writer_control(bound)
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
            # With the actual C receipt, the exact bound raw adapter may
            # now perform its own real unlock and physical connection close.
            # No native writer invoked and no commit witness existed.
            assert lifecycle._control_close is None
            assert lifecycle.disposition is Disposition.KEEP_CHARGED_CLOSE_UNCONFIRMED
            assert bound is not None
            control_close_attempted = True
            await close_bound_raw_writer_control(bound)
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
            control_receipt = lifecycle._control_close
            assert control_receipt is not None
            assert control_receipt.owner_token is lifecycle._owner_token
            assert control_receipt.attempt_id == started.id
            assert lock._cleanup_facts is None  # exact one-use consumption
            assert lifecycle.disposition is Disposition.RECONCILE_STARTED
            with pytest.raises(LakeWriteLockUnavailable):
                await close_bound_raw_writer_control(bound)
            with pytest.raises(LakeWriteLockUnavailable):
                await lock.close_unused()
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
            # Test-only cleanup. No raw control close after missing C receipt,
            # nor a second close attempt after possible unknown cleanup.
            try:
                if bound is None and lock._owner_binding is None:
                    await lock.close_unused()
                elif (
                    bound is not None
                    and not control_close_attempted
                    and lifecycle is not None
                    and lifecycle._mount_close is not None
                ):
                    control_close_attempted = True
                    await close_bound_raw_writer_control(bound)
            finally:
                await peer.close()
                await monitor.close()

    async def bounded_fixture() -> None:
        db = await Database.open(migrated_db.app_secret, max_size=2, application_name="df-test")
        try:
            await body(db)
        finally:
            if isolated_post_take:
                # The sole isolated test deliberately holds the product
                # slot. End only the test-owned pool; no product close fact.
                db.terminate()
            else:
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
