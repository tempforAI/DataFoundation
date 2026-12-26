"""Configuration adapter tests using real Settings and DuckDB."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest

from datafoundation.config import Role, Settings
from datafoundation.engine.async_query import QueryContext
from datafoundation.engine.factory import EngineUnavailable
from datafoundation.engine.runtime import ServerSnapshotRuntime, WorkerSnapshotSettings
from datafoundation.engine.worker import worker_snapshot

TENANT = UUID(int=81)
JOB = UUID(int=82)


def _settings(tmp_path: Path, role: Role, budget: int | None = None) -> Settings:
    return Settings(
        role,
        {
            "DF_DATA_DIR": str(tmp_path),
            "DF_ENGINE_MEMORY_BUDGET": budget,
            "DF_ENGINE_MAX_INSTANCES": 2,
            "DF_ENGINE_TENANT_CONCURRENCY": 3,
            "DF_WORKER_TASK_MEMORY": 256,
            "DF_WORKER_THREADS": 1,
        },
    )


@pytest.mark.asyncio
@pytest.mark.req("08:S-09")
async def test_server_settings_activate_real_snapshot(tmp_path: Path) -> None:
    (tmp_path / "files" / str(TENANT)).mkdir(parents=True)
    ext = tmp_path / "extensions"
    ext.mkdir()
    runtime = ServerSnapshotRuntime.from_settings(
        _settings(tmp_path, Role.SERVER), ext, container_limit_mib=1000
    )
    try:
        assert runtime.cache.limits.memory_budget_mib == 600
        assert runtime.cache.limits.tenant_concurrency == 3
        runtime.activate(TENANT, 1)
        result = await runtime.engine.query(
            QueryContext(TENANT, 1, JOB), "SELECT 42", max_rows=1, timeout_s=2
        )
        assert result.rows == ((42,),)
    finally:
        assert runtime.close()


@pytest.mark.req("08:S-05")
def test_worker_settings_bind_task_identity_and_memory(tmp_path: Path) -> None:
    (tmp_path / "files" / str(TENANT)).mkdir(parents=True)
    (tmp_path / "tmp" / "worker" / str(TENANT)).mkdir(parents=True)
    ext = tmp_path / "extensions"
    ext.mkdir()
    runtime = WorkerSnapshotSettings.from_settings(_settings(tmp_path, Role.WORKER, 512), ext)
    with worker_snapshot(runtime.task(TENANT, JOB)) as conn:
        assert conn.execute("SELECT current_setting('threads')").fetchone() == (1,)
    with pytest.raises(EngineUnavailable):
        runtime.task(TENANT, JOB, memory_mib=513)


@pytest.mark.req("08:S-09")
def test_invalid_role_and_budget_fail_closed(tmp_path: Path) -> None:
    for role in (Role.WORKER, Role.TOOLS):
        with pytest.raises(EngineUnavailable):
            ServerSnapshotRuntime.from_settings(_settings(tmp_path, role, 512), tmp_path)
    with pytest.raises(EngineUnavailable):
        ServerSnapshotRuntime.from_settings(_settings(tmp_path, Role.SERVER), tmp_path)
    with pytest.raises(EngineUnavailable):
        ServerSnapshotRuntime.from_settings(
            _settings(tmp_path, Role.SERVER, 1024), tmp_path, container_limit_mib=512
        )
    # A budget below the physical limit can still violate the 80% maximum.
    with pytest.raises(EngineUnavailable, match="invalid engine memory budget"):
        ServerSnapshotRuntime.from_settings(
            _settings(tmp_path, Role.SERVER, 801), tmp_path, container_limit_mib=1000
        )
    with pytest.raises(EngineUnavailable, match="invalid engine memory budget"):
        WorkerSnapshotSettings.from_settings(
            _settings(tmp_path, Role.WORKER, 801), tmp_path, container_limit_mib=1000
        )
    with pytest.raises(EngineUnavailable):
        WorkerSnapshotSettings.from_settings(_settings(tmp_path, Role.SERVER, 512), tmp_path)
    with pytest.raises(EngineUnavailable):
        WorkerSnapshotSettings.from_settings(_settings(tmp_path, Role.WORKER, 128), tmp_path)


@pytest.mark.parametrize(("total", "reserved"), [(512, 0), (1023, 0), (1024, 512), (2048, 512)])
def test_api_projection_reservation_is_inside_total_budget(
    tmp_path: Path, total: int, reserved: int
) -> None:
    runtime = ServerSnapshotRuntime.from_settings(
        _settings(tmp_path, Role.SERVER, total),
        tmp_path,
        # The configured engine budget is inside the actual container's
        # documented maximum 80%; retain the exact tested reserve totals.
        container_limit_mib=(total * 5 + 3) // 4,
        reserve_api_projection=True,
    )
    try:
        assert runtime.api_projection_reserved_mib == reserved
        assert runtime.cache.limits.memory_budget_mib + reserved == total
        assert runtime.cache.limits.memory_budget_mib >= 512
    finally:
        assert runtime.close()


@pytest.mark.parametrize(
    ("total", "enabled"), [(512, False), (1024, False), (1535, False), (1536, True), (2048, True)]
)
def test_federated_reserve_with_api_preserves_main_budget(
    tmp_path: Path, total: int, enabled: bool
) -> None:
    runtime = ServerSnapshotRuntime.from_settings(
        _settings(tmp_path, Role.SERVER, total),
        tmp_path,
        # The configured engine budget is inside the actual container's
        # documented maximum 80%; retain the exact tested reserve totals.
        container_limit_mib=(total * 5 + 3) // 4,
        reserve_api_projection=True,
        reserve_federated=True,
    )
    try:
        assert (runtime.federated is not None) is enabled
        assert (
            runtime.cache.limits.memory_budget_mib
            + runtime.api_projection_reserved_mib
            + 512 * enabled
            == total
        )
        assert runtime.cache.limits.memory_budget_mib >= 512
        assert runtime.cache.limits.max_instances == 2 - enabled
    finally:
        assert runtime.close()


def test_federated_requires_measured_container_limit(tmp_path: Path) -> None:
    runtime = ServerSnapshotRuntime.from_settings(
        _settings(tmp_path, Role.SERVER, 2048),
        tmp_path,
        reserve_api_projection=True,
        reserve_federated=True,
    )
    try:
        assert runtime.federated is None
        assert runtime.cache.limits.memory_budget_mib == 1536
    finally:
        assert runtime.close()
