"""Actual worker registry and PostgreSQL heartbeat/claim separation (no external writes)."""

from pathlib import Path
from uuid import uuid4

import pytest

from datafoundation.ai.runtime import catalog_available
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, load_settings
from datafoundation.connect.master_sync import runtime
from datafoundation.connect.master_sync.cron import TICK_KIND
from datafoundation.engine.factory import EngineUnavailable
from datafoundation.jobs.queue import claim, enqueue
from datafoundation.jobs.registry import Registry
from datafoundation.jobs.runtime import Runtime
from datafoundation.store import Database
from tests.connect.master_sync.test_master_sync import T
from tests.connect.master_sync.test_runtime_admission import settings, unused_job
from tests.live.connect.master_sync.test_coordinator import seed
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_actual_registry_claim_marker_and_bounded_repair(
    migrated_db: MetaDb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ext = tmp_path / "extensions"
    ext.mkdir()
    cfg = settings(tmp_path, Role.WORKER)
    server = load_settings(base_env(), Role.SERVER)

    def base_registry() -> Registry:
        registry = Registry()
        registry.register("file_ingest", unused_job)
        registry.register("ai_catalog", unused_job)
        return registry

    async def body(db: Database) -> None:
        # Synthetic fixture measured cgroup limit is not a production proof.
        monkeypatch.setattr(runtime, "container_memory_mib", lambda: None)
        absent = base_registry()
        before = absent.kinds()
        with pytest.raises(EngineUnavailable):
            runtime.register_shared_cron_worker(absent, db, cfg, ext)
        assert absent.kinds() == before
        assert not await runtime.master_cron_available(db, server)

        monkeypatch.setattr(runtime, "container_memory_mib", lambda: 1280)
        old = base_registry()
        old_id = runtime.register_shared_master_worker(old, db, cfg, ext)
        old_runtime = Runtime(db, cfg, SYSTEM_CLOCK, role="worker", registry=old, worker_id=old_id)
        await old_runtime._beat()
        assert len(old_id.split(":")) == 4
        assert await runtime.master_available(db, server)
        assert not await runtime.master_cron_available(db, server)
        assert TICK_KIND not in old_runtime.executor.kinds

        registry = base_registry()
        binding = runtime.register_shared_cron_worker(registry, db, cfg, ext)
        assert binding.worker_id.split(":")[3:] == ["master-file-v1", "master-cron-v1"]
        assert TICK_KIND in registry.claimable(embedded=False)
        assert TICK_KIND not in registry.claimable(embedded=True)
        with pytest.raises(ValueError, match="cron worker registration incomplete"):
            Runtime(db, cfg, SYSTEM_CLOCK, role="worker", registry=registry)
        with pytest.raises(ValueError, match="cron worker registration incomplete"):
            Runtime(
                db,
                cfg,
                SYSTEM_CLOCK,
                role="worker",
                registry=old,
                worker_id=binding.worker_id,
                master_cron=binding,
            )
        worker = Runtime(
            db,
            cfg,
            SYSTEM_CLOCK,
            role="worker",
            registry=registry,
            worker_id=binding.worker_id,
            master_cron=binding,
        )
        assert not await runtime.master_cron_available(db, server)
        await worker._beat()
        assert await runtime.master_cron_available(db, server)
        assert await runtime.master_available(db, server)
        assert await catalog_available(db, server)

        await seed(db)
        # No existing slot: repair must not synthesize a legacy schedule.
        await binding.repair.batch()
        async with db.in_tenant(T) as tx:
            assert await tx.fetchval("SELECT count(*) FROM df.master_sync_schedules") == 0
            job = await enqueue(
                tx,
                tenant_id=T,
                kind=TICK_KIND,
                target_id=uuid4(),
                idempotency_key=f"fixture:{uuid4()}",
                payload={"generation": str(uuid4()), "occurrence": str(uuid4())},
            )
        assert job is not None
        assert await claim(db, old_runtime.executor.kinds, 2, old_id) is None
        claimed = await claim(db, worker.executor.kinds, 2, binding.worker_id)
        assert claimed is not None and claimed.id == job and claimed.kind == TICK_KIND
        # Only actual fresh worker heartbeats qualify, independent of marker shape.
        async with db.platform() as tx:
            await tx.execute(
                "UPDATE df.df_worker_heartbeats SET beat_at=clock_timestamp() - "
                "interval '91 seconds' WHERE worker_id=$1",
                binding.worker_id,
            )
        assert await runtime.master_available(db, server)
        assert not await runtime.master_cron_available(db, server)
        await worker._beat()
        assert await runtime.master_cron_available(db, server)
        async with db.platform() as tx:
            await tx.execute(
                "UPDATE df.df_worker_heartbeats SET beat_at=clock_timestamp() + "
                "interval '1 hour' WHERE worker_id=$1",
                binding.worker_id,
            )
        assert not await runtime.master_cron_available(db, server)
        await worker._remove_beat()
        await old_runtime._remove_beat()

    run(with_db(migrated_db, body))
