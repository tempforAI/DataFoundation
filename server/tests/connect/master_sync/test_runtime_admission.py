"""Light deterministic admission and actual registry composition (no native or PG)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import cast
from uuid import UUID

import pytest

from datafoundation.config import Role, Settings, load_settings
from datafoundation.connect.master_sync import runtime
from datafoundation.connect.master_sync.admission import FileAdmissionReader
from datafoundation.connect.master_sync.coordinator import MasterSyncCoordinator, _snapshot
from datafoundation.connect.master_sync.mapping import MappingError
from datafoundation.engine.factory import EngineUnavailable
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.store import Database
from datafoundation.store.db import Row
from tests.connect.master_sync.test_coordinator_boundary import Target
from tests.connect.master_sync.test_file_reader_boundary import FileMeta
from tests.connect.master_sync.test_master_sync import SPEC, M, T, U
from tests.support.env import base_env


def settings(root: Path, role: Role, concurrency: str = "1", memory: str = "256MiB") -> Settings:
    loaded = load_settings(
        base_env(
            DF_ENGINE_MEMORY_BUDGET="1GiB",
            DF_WORKER_CONCURRENCY=concurrency,
            DF_WORKER_TASK_MEMORY=memory,
        ),
        role,
    )
    return Settings(loaded.role, {**loaded.values, "DF_DATA_DIR": str(root)})


async def unused_job(ctx: JobContext) -> Mapping[str, object]:
    raise AssertionError("registration test must never execute a job")


def test_real_registry_combined_budget_and_compatible_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ext = tmp_path / "extensions"
    ext.mkdir()
    db = cast(Database, object())
    registry = Registry()
    registry.register("file_ingest", unused_job)
    registry.register("ai_catalog", unused_job)
    monkeypatch.setattr(runtime, "container_memory_mib", lambda: 1280)
    worker_id = runtime.register_shared_master_worker(
        registry, db, settings(tmp_path, Role.WORKER), ext
    )
    fields = worker_id.split(":")
    assert len(fields) == 4 and fields[2].startswith("export-audit-catalog-")
    assert fields[3] == "master-file-v1"
    assert set(registry.kinds()) == {
        "file_ingest",
        "ai_catalog",
        "export_run",
        "audit_export_run",
        "master_sync",
    }
    assert registry.get("master_sync") is not None
    with pytest.raises(EngineUnavailable):
        runtime.register_shared_master_worker(registry, db, settings(tmp_path, Role.WORKER), ext)


@pytest.mark.parametrize(
    "case",
    [
        "embedded",
        "unknown",
        "missing_file",
        "absent_cgroup",
        "budget",
        "over_80_percent",
        "default_1gib",
    ],
)
def test_worker_admission_fail_closed_without_mutating_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    ext = tmp_path / "extensions"
    ext.mkdir()
    db = cast(Database, object())
    registry = Registry()
    if case != "missing_file":
        registry.register("file_ingest", unused_job)
    if case == "unknown":
        registry.register("sync_run", unused_job)
    monkeypatch.setattr(
        runtime,
        "container_memory_mib",
        lambda: (
            None
            if case == "absent_cgroup"
            else (1024 if case in {"over_80_percent", "default_1gib"} else 1280)
        ),
    )
    cfg = settings(
        tmp_path,
        Role.SERVER if case == "embedded" else Role.WORKER,
        concurrency="2" if case == "budget" else "1",
        memory="512MiB" if case == "budget" else "256MiB",
    )
    if case == "default_1gib":
        loaded = load_settings(
            base_env(DF_WORKER_CONCURRENCY="1", DF_WORKER_TASK_MEMORY="512MiB"), Role.WORKER
        )
        cfg = Settings(loaded.role, {**loaded.values, "DF_DATA_DIR": str(tmp_path)})
    before = registry.kinds()
    with pytest.raises(EngineUnavailable):
        runtime.register_shared_master_worker(registry, db, cfg, ext)
    assert registry.kinds() == before


class AdmissionMeta(FileMeta):
    row_count: int | None = 2

    async def fetch(self, sql: str, *args: object) -> list[Row]:
        result = await super().fetch(sql, *args)
        if "FROM df.datasets d JOIN df.file_versions" in sql and result:
            return [{**row, "row_estimate": self.row_count} for row in result]
        return result


@pytest.mark.asyncio
async def test_metadata_only_save_and_enqueue_recheck(tmp_path: Path) -> None:
    meta = AdmissionMeta(tmp_path)
    path = tmp_path / meta.path
    path.parent.mkdir(parents=True)
    # Pure metadata admission only stats an already registered immutable file.
    # This test does not pretend these bytes are valid Parquet and never reads them.
    path.write_bytes(b"synthetic metadata witness")
    path.chmod(0o444)
    db = cast(Database, meta)
    target = Target()

    async def factory(tenant: UUID) -> Target:
        assert tenant == T
        return target

    reader = FileAdmissionReader(tmp_path)
    service = MasterSyncCoordinator(db, factory, reader, admission=reader)
    await service.save(SPEC, U, {"type": "manual"})
    meta.row_count = 10001
    with pytest.raises(MappingError, match="source_too_large"):
        await service.enqueue_run(T, U, M)
    meta.row_count = None
    with pytest.raises(MappingError, match="source_incomplete"):
        await service.enqueue_run(T, U, M)
    meta.row_count = 2
    meta.identity = "member"
    with pytest.raises(MappingError, match="permission_denied"):
        await service.enqueue_run(T, U, M)
    meta.identity = "owner"
    meta.required_filters = ("code",)
    with pytest.raises(MappingError, match="filter_not_verified"):
        await service.enqueue_run(T, U, M)
    meta.required_filters = ()
    path.chmod(0o600)
    with pytest.raises(MappingError, match="source_snapshot_changed"):
        await service.enqueue_run(T, U, M)
    path.chmod(0o444)
    assert (await service.enqueue_run(T, U, M)).job_id == meta.jid
    assert target.calls == 0
    vm, _, owner, _ = await service._validate(SPEC, U, target)
    with pytest.raises(MappingError, match="source_job_required"):
        await reader.read(vm, owner)
    async with db.in_tenant(T) as tx:
        snapshot, _ = await _snapshot(tx, T, U)
        with pytest.raises(MappingError, match="permission_denied"):
            await reader.check(tx, SPEC, snapshot, frozenset(), service.clock.now())


def test_cron_worker_uses_validated_deployment_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ext = tmp_path / "extensions"
    ext.mkdir()
    loaded = load_settings(
        base_env(
            DF_ENGINE_MEMORY_BUDGET="1GiB",
            DF_WORKER_CONCURRENCY="1",
            DF_WORKER_TASK_MEMORY="256MiB",
            DF_SCHEDULE_MIN_INTERVAL_SECONDS="120",
        ),
        Role.WORKER,
    )
    cfg = Settings(loaded.role, {**loaded.values, "DF_DATA_DIR": str(tmp_path)})
    registry = Registry()
    registry.register("file_ingest", unused_job)
    monkeypatch.setattr(runtime, "container_memory_mib", lambda: 1280)
    binding = runtime.register_shared_cron_worker(registry, cast(Database, object()), cfg, ext)
    coordinator = getattr(binding.repair.ticks.admit, "__self__", None)
    assert isinstance(coordinator, MasterSyncCoordinator)
    assert coordinator.min_interval == 120
