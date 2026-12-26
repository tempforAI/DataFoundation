"""Actual worker entry assembly: startup checks, shared budget and real capability beat."""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

import pytest

from datafoundation import entrypoints, startup
from datafoundation.config import Role, Settings
from datafoundation.connect.master_sync import runtime as master_runtime
from datafoundation.gateway import assembly
from datafoundation.startup import Booted, StartupFailed, boot
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run

pytestmark = [pytest.mark.live, pytest.mark.security, pytest.mark.req("14:14-21")]


@pytest.mark.parametrize("concurrency, master_enabled", [("2", False), ("1", True)])
def test_product_worker_shared_export_budget_heartbeat(
    ns_empty_db: MetaDb,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    concurrency: str,
    master_enabled: bool,
) -> None:
    root = tmp_path.resolve()
    for part in ("lake", "files", "incoming", "tmp/worker"):
        (root / part).mkdir(parents=True, exist_ok=True)
    ext = Path(os.environ.get("DF_TEST_ENGINE_EXT_DIR", "/opt/df/duckdb_extensions"))
    assert (ext / "duckdb-extensions.lock").is_file()
    env = base_env(
        ns_empty_db.app_dsn,
        ns_empty_db.owner_dsn,
        DF_ENGINE_MEMORY_BUDGET="1GiB",
        DF_WORKER_CONCURRENCY=concurrency,
        DF_WORKER_TASK_MEMORY="512MiB",
    )
    # Actual allowed boot() data_root/external lock test seam; no host /data.
    # Simulated finite cgroup capacity for deterministic CI budget boundary.
    monkeypatch.setattr(assembly, "container_memory_mib", lambda: 2048)
    monkeypatch.setattr(master_runtime, "container_memory_mib", lambda: 2048)
    monkeypatch.setattr(startup, "EXTENSION_DIR", ext)
    beat_file = root / "worker.alive"
    monkeypatch.setattr(entrypoints, "HEARTBEAT_FILE", beat_file)

    async def body() -> None:
        for part in ("lake", "files"):
            (root / part).chmod(0o500)
        server = await boot(env, Role.SERVER, data_root=root, ext_dir=ext)
        server_settings = server.settings
        await server.db.close()
        for part in ("lake", "files"):
            (root / part).chmod(0o700)
        worker = await boot(env, Role.WORKER, data_root=root, ext_dir=ext)
        settings = Settings(
            worker.settings.role, {**worker.settings.values, "DF_DATA_DIR": str(root)}
        )
        prepared = Booted(settings, worker.db, worker.hook)
        try:
            bad = Settings(
                settings.role,
                {**settings.values, "DF_ENGINE_MEMORY_BUDGET": 512, "DF_WORKER_CONCURRENCY": 2},
            )
            with pytest.raises(StartupFailed, match="worker_engine_budget_unavailable"):
                await entrypoints.run_worker(Booted(bad, worker.db, worker.hook), asyncio.Event())
            assert not beat_file.exists()
            async with worker.db.platform() as tx:
                assert await tx.fetchval("SELECT count(*) FROM df.df_worker_heartbeats") == 0
            stop = asyncio.Event()
            task = asyncio.create_task(entrypoints.run_worker(prepared, stop))
            try:
                for _ in range(200):
                    if task.done():
                        await task
                        raise AssertionError("worker stopped before heartbeat")
                    async with worker.db.platform() as tx:
                        marker = await tx.fetchval(
                            "SELECT worker_id FROM df.df_worker_heartbeats WHERE role='worker'"
                        )
                    if marker is not None:
                        break
                    await asyncio.sleep(0.025)
                else:
                    raise AssertionError("actual worker heartbeat timed out")
                assert re.fullmatch(
                    r"[^:]+:\d+:export-audit-catalog-[0-9a-f]{8}"
                    + (":master-file-v1:master-cron-v1" if master_enabled else ""),
                    marker,
                )
                assert (
                    await master_runtime.master_available(worker.db, server_settings)
                    is master_enabled
                )
                assert not await master_runtime.master_available(worker.db, settings)
                assert (
                    await master_runtime.master_cron_available(worker.db, server_settings)
                    is master_enabled
                )
                assert not await master_runtime.master_cron_available(worker.db, settings)
                assert beat_file.exists()
                from datafoundation.ai.runtime import catalog_available

                assert await catalog_available(worker.db, settings)
            finally:
                stop.set()
                await asyncio.wait_for(task, timeout=15)
            async with worker.db.platform() as tx:
                assert await tx.fetchval("SELECT count(*) FROM df.df_worker_heartbeats") == 0
        finally:
            await worker.db.close()

    run(body())
