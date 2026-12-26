"""Real TLS PG16 guarded worker mount and complete native cleanup."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import threading
from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4

import asyncpg
import pytest

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import postgres, postgres_attach, postgres_guard, service
from datafoundation.connect.discovery import register_discovery
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.native_identity import parse_bound
from datafoundation.connect.postgres_attach import AttachUnavailable
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.connect.source_slots import SOURCE_SLOTS, SourceBusy
from datafoundation.engine import worker_postgres as pg
from datafoundation.engine.factory import EngineUnavailable
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.engine.worker import await_owned_thread
from datafoundation.jobs.queue import claim
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.live.connect.test_postgres_probe import target  # noqa: F401
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import meta_cluster, migrated_db, with_db  # noqa: F401
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant

pytestmark = pytest.mark.live


@pytest.mark.security
def test_actual_reserved_worker_postgres(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],  # noqa: F811
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    meta: MetaDb = request.getfixturevalue("migrated_db")
    original, password, policy, _, _ = target
    ca_path = os.environ.get("DF_TEST_TLS_CA")
    if not ca_path:
        if os.environ.get("DF_TEST_GATE") == "1":
            pytest.fail("synthetic TLS CA fixture missing")
        pytest.skip("synthetic TLS CA fixture required")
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

    for module in (postgres, postgres_attach, postgres_guard, service):
        monkeypatch.setattr(module, "pin_target", synthetic_pin)
    settings = load_settings(
        base_env(
            db_url=meta.app_dsn,
            admin_url=meta.owner_dsn,
            DF_TIER="2",
            DF_WORKER_CONCURRENCY="1",
            DF_ENGINE_MEMORY_BUDGET="1024MiB",
        ),
        Role.WORKER,
        phase=2,
    )
    settings = replace(settings, values={**settings.values, "DF_DATA_DIR": str(tmp_path)})
    # Explicit synthetic cgroup value isolates native proof from runner resource
    # visibility; production always measures the actual hierarchy.
    monkeypatch.setattr(pg, "measured_memory_limit_bytes", lambda: 2048 * 1024 * 1024)
    extension = Path(os.environ["DF_TEST_ENGINE_EXT_DIR"])
    worker = WorkerSnapshotSettings.from_settings(settings, extension, container_limit_mib=2048)

    async def body(db: Database) -> None:
        await initialize_source_epoch(db, settings.master_key)
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
            )
            await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        principal = await resolve_session(db, owner.token)
        svc = service.SourceService(db, settings.master_key, policy)
        source = await svc.create(
            principal,
            DatabaseSource(
                "orders", "Orders", "postgresql", config, max_concurrency=2, query_timeout_seconds=6
            ),
            password,
        )
        assert (await svc.test(principal, source.id)).ok
        await svc.enable(principal, source.id)
        jobs = Registry()
        register_discovery(jobs, settings)
        entry = jobs.get("source_discovery")
        assert entry is not None
        job = await claim(db, ("source_discovery",), 2, "synthetic-worker")
        assert job is not None
        result = await entry.handler(JobContext(db, job, SYSTEM_CLOCK))
        assert result is not None and result["truncated"] is False
        dataset = uuid4()
        async with db.in_tenant(tenant) as tx:
            physical = json.loads(
                await tx.fetchval(
                    "SELECT native_identity::text FROM df.source_objects "
                    "WHERE discovery_id=$1 AND object_name='orders'",
                    UUID(job.payload["discovery_id"]),
                )
            )
            identity = parse_bound(physical, 1)
            assert identity is not None
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,origin,source_id,
                physical,owner_id) VALUES($1,$2,'orders','orders','federated','table',
                $3,$4::jsonb,$5)""",
                dataset,
                tenant,
                source.id,
                json.dumps(
                    {
                        "schema": "public",
                        "table": "orders",
                        "config_version": 1,
                        "discovery_id": job.payload["discovery_id"],
                        "native_identity": physical,
                    }
                ),
                owner.user_id,
            )
            for i, (name, logical, native) in enumerate(
                (
                    ("id", "integer", "INTEGER"),
                    ("amount", "decimal(12,2)", "DECIMAL(12,2)"),
                    ("note", "string", "VARCHAR"),
                ),
                1,
            ):
                await tx.execute(
                    """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                    source_column,logical_type,engine_type,sensitivity)
                    VALUES($1,$2,$3,$4,$5,$5,$6,$7,'public')""",
                    uuid4(),
                    tenant,
                    dataset,
                    i,
                    name,
                    logical,
                    native,
                )
        (tmp_path / "files" / str(tenant)).mkdir(parents=True)
        parent = tmp_path / "tmp" / "worker" / str(tenant)
        parent.mkdir(parents=True)
        spec = worker.task(tenant, uuid4(), preload=("postgres",))
        spill = parent / str(spec.job_id)
        locator = pg.WorkerPostgresLocator(tenant, source.id, dataset, 1, identity)
        async with pg.open_reserved_worker_postgres(
            db, settings, spec, locator, timeout_s=10
        ) as read:
            assert read.effective_timeout_s == 6
            assert spill.is_dir()
            name = ".".join('"' + part + '"' for part in postgres_guard.guarded_relation(dataset))
            rows = await await_owned_thread(
                lambda: read.connection.execute(f"SELECT id FROM {name} ORDER BY id").fetchall()  # noqa: S608
            )
            assert rows == [(1,), (2,)]
            with pytest.raises(SourceBusy):
                await SOURCE_SLOTS.acquire(tenant, source.id, 2, timeout_s=0)
            with pytest.raises(EngineUnavailable):
                async with pg.open_reserved_worker_postgres(
                    db, settings, replace(spec, job_id=uuid4()), locator, timeout_s=2
                ):
                    pytest.fail("worker reservation must precede source I/O")
        assert not spill.exists()
        async with SOURCE_SLOTS.hold(tenant, source.id, 2, weight=2, timeout_s=0):
            pass
        async with pg.open_reserved_worker_postgres(
            db, settings, spec, locator, timeout_s=2
        ) as read:
            assert read.effective_timeout_s == 2
        assert not spill.exists()

        # Actual source session count after physical close, not just a mock lease.
        live_dsn = request.getfixturevalue("live_dsn")
        monitor = await asyncpg.connect(live_dsn("pg16"), database=config.database)
        entered, release = threading.Event(), threading.Event()

        async def count_sessions() -> int:
            return int(
                await monitor.fetchval(
                    "SELECT count(*) FROM pg_catalog.pg_stat_activity "
                    "WHERE datname=current_database() AND usename=$1",
                    config.username,
                )
            )

        async def canceled_native() -> None:
            async with pg.open_reserved_worker_postgres(
                db, settings, spec, locator, timeout_s=6
            ) as read:

                def native() -> None:
                    rows = read.connection.execute(f"SELECT id FROM {name} ORDER BY id").fetchall()  # noqa: S608
                    assert rows == [(1,), (2,)]
                    entered.set()
                    assert release.wait(3)

                await await_owned_thread(native)

        pending = asyncio.create_task(canceled_native())
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            assert await count_sessions() == 2
            pending.cancel()
            await asyncio.sleep(0.01)
            pending.cancel()
            await asyncio.sleep(0.01)
            assert not pending.done() and spill.exists()
            with pytest.raises(SourceBusy):
                await SOURCE_SLOTS.acquire(tenant, source.id, 2, timeout_s=0)
            assert await count_sessions() == 2
        finally:
            release.set()
        try:
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert await count_sessions() == 0
            assert not spill.exists()
            async with SOURCE_SLOTS.hold(tenant, source.id, 2, weight=2, timeout_s=0):
                pass
            # Body may finish, but changed source metadata must deny completion.
            with pytest.raises(AttachUnavailable):
                async with pg.open_reserved_worker_postgres(
                    db, settings, spec, locator, timeout_s=6
                ):
                    async with db.in_tenant(tenant) as tx:
                        await tx.execute(
                            "UPDATE df.sources SET updated_at=clock_timestamp() WHERE id=$1",
                            source.id,
                        )
            assert await count_sessions() == 0
            assert not spill.exists()
        finally:
            await monitor.close()

    run(with_db(meta, body))
