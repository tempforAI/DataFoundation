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
    assert worker_id.split(":")[-1].startswith("export-")
    assert registry.get("export_run") is not None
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
