from pathlib import Path

import pytest

from datafoundation.config import Role, load_settings
from datafoundation.engine.factory import EngineUnavailable
from datafoundation.gateway.exports.runtime import register_shared_export_worker
from datafoundation.jobs.registry import JobContext, Registry
from tests.support.env import base_env


async def _handler(ctx: JobContext) -> None:
    pass


@pytest.mark.security
@pytest.mark.req("08:S-09")
def test_export_real_worker_registration_requires_worst_case_budget(tmp_path: Path) -> None:
    settings = load_settings(
        base_env(
            DF_ENGINE_MEMORY_BUDGET="1GiB",
            DF_WORKER_TASK_MEMORY="256MiB",
            DF_WORKER_CONCURRENCY="2",
        ),
        Role.WORKER,
    )
    registry = Registry()
    registry.register("file_ingest", _handler)
    worker_id = register_shared_export_worker(
        registry, settings, tmp_path, container_limit_mib=2048
    )
    assert worker_id.split(":")[-1].startswith("export-audit-")
    assert registry.get("export_run") is not None
    assert registry.get("audit_export_run") is not None
    for insufficient in ("768MiB", "512MiB"):
        limited = load_settings(
            base_env(
                DF_ENGINE_MEMORY_BUDGET=insufficient,
                DF_WORKER_TASK_MEMORY="256MiB",
                DF_WORKER_CONCURRENCY="2",
            ),
            Role.WORKER,
        )
        denied = Registry()
        denied.register("file_ingest", _handler)
        with pytest.raises(EngineUnavailable, match="memory budget"):
            register_shared_export_worker(denied, limited, tmp_path, container_limit_mib=2048)
        assert denied.get("export_run") is None
    unknown = Registry()
    unknown.register("model_run", _handler)
    with pytest.raises(EngineUnavailable, match="unsupported"):
        register_shared_export_worker(unknown, settings, tmp_path, container_limit_mib=2048)
    server = load_settings(base_env(DF_ENGINE_MEMORY_BUDGET="1GiB"), Role.SERVER)
    with pytest.raises(EngineUnavailable, match="unsupported"):
        register_shared_export_worker(Registry(), server, tmp_path, container_limit_mib=2048)


@pytest.mark.security
@pytest.mark.req("08:S-09")
def test_embedded_registration_requires_actual_server_cache_and_config(tmp_path: Path) -> None:
    from typing import cast

    from datafoundation.engine.async_query import AsyncSnapshotEngine
    from datafoundation.engine.cache import CacheLimits, InstanceCache
    from datafoundation.engine.runtime import ServerSnapshotRuntime
    from datafoundation.gateway.exports.runtime import register_embedded_export_runtime
    from datafoundation.gateway.file_publisher import FileCatalogPublisher
    from datafoundation.gateway.registry import TrustedCatalogRegistry
    from datafoundation.gateway.service import QueryService
    from datafoundation.store import Database

    server = load_settings(base_env(DF_JOBS_EMBEDDED="true"), Role.SERVER)
    disabled = load_settings(base_env(DF_JOBS_EMBEDDED="false"), Role.SERVER)
    cache = InstanceCache(CacheLimits(512))
    runtime = ServerSnapshotRuntime(tmp_path, tmp_path, cache, AsyncSnapshotEngine(cache))
    registry = TrustedCatalogRegistry(runtime)
    service = QueryService(cast(Database, object()), registry)
    try:
        with pytest.raises(EngineUnavailable, match="unsupported"):
            register_embedded_export_runtime(Registry(), server, service)
        service.publisher = FileCatalogPublisher(registry)
        with pytest.raises(EngineUnavailable, match="unsupported"):
            register_embedded_export_runtime(Registry(), disabled, service)
        unknown = Registry()
        unknown.register("model_run", _handler)
        with pytest.raises(EngineUnavailable, match="unsupported"):
            register_embedded_export_runtime(unknown, server, service)
        valid = Registry()
        marker = register_embedded_export_runtime(valid, server, service)
        assert marker.split(":")[-1].startswith("embedded-export-audit-")
        assert valid.get("export_run") is not None
        assert valid.get("audit_export_run") is not None
        assert cache.live_instances == 0  # registration allocates no native instance
    finally:
        assert runtime.close()
