"""Locked native source tests with deterministic metastore boundary (live PG separate)."""

from __future__ import annotations

import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.connect.master_sync.coordinator import MasterSyncCoordinator
from datafoundation.connect.master_sync.file_reader import (
    FileSourceReader,
    Limits,
    _supported,
    _value,
)
from datafoundation.connect.master_sync.mapping import MappingError, Transform
from datafoundation.engine.factory import EngineUnavailable, SnapshotSpec
from datafoundation.engine.file_views import relative_file
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.jobs.errors import JobFailed, LeaseLost
from datafoundation.jobs.registry import JobContext
from datafoundation.store import Database
from datafoundation.store.db import Row
from tests.connect.master_sync.test_coordinator_boundary import FixedMeta, Target
from tests.connect.master_sync.test_master_sync import NOW, SPEC, VM, D, M, T, U
from tests.engine.probe import EngineProbe


class FileMeta(FixedMeta):
    def __init__(self, root: Path) -> None:
        super().__init__()
        self.source_id, self.version_id = uuid4(), uuid4()
        self.path = relative_file(T, self.source_id, self.version_id, "assets")
        self.root = root
        self.published = True
        self.fail_read_audit = False
        self.required_filters: tuple[str, ...] = ()

    async def fetch(self, sql: str, *args: object) -> list[Row]:
        if "FROM df.datasets d JOIN df.file_versions" in sql:
            return (
                [
                    dict(
                        id=D,
                        name="assets",
                        space="raw",
                        updated_at=NOW,
                        physical=json.dumps(
                            {"file_version_id": str(self.version_id), "path": str(self.path)}
                        ),
                        required_filters=self.required_filters,
                        row_estimate=2,
                        version_id=self.version_id,
                        source_id=self.source_id,
                        source_type="file",
                        status="ready",
                    )
                ]
                if self.published
                else []
            )
        if "FROM df.sources" in sql:
            return []
        return await super().fetch(sql, *args)

    async def fetchval(self, sql: str, *args: object) -> object:
        if "SELECT 1 FROM df.df_jobs" in sql:
            return 1 if self.lease else None
        if "INSERT INTO df.audit_log" in sql and args[4] == "master_sync.source_read":
            if self.fail_read_audit:
                raise RuntimeError("synthetic unavailable audit")
        return await super().fetchval(sql, *args)


@pytest.fixture
def native(tmp_path: Path) -> tuple[FileMeta, WorkerSnapshotSettings]:
    root = tmp_path.resolve()
    ext = root / "extensions"
    ext.mkdir()
    (root / "tmp" / "worker" / str(T)).mkdir(parents=True)
    meta = FileMeta(root)
    path = root / meta.path
    path.parent.mkdir(parents=True)
    with EngineProbe.locked(SnapshotSpec(root, ext, T)) as db:
        # The actual locked factory writes only the owned synthetic fixture.
        escaped = str(path).replace("'", "''")
        db.execute(
            f"COPY (SELECT * FROM (VALUES ('one','One'),('two','Two')) t(code,name)) "  # noqa: S608 -- owned fixture path
            f"TO '{escaped}' (FORMAT PARQUET)"
        )
    path.chmod(0o444)
    return meta, WorkerSnapshotSettings(root, ext, 256, 1, 1024)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limits", "error"),
    [
        (Limits(), None),
        (Limits(max_rows=1), "source_too_large"),
        (Limits(max_bytes=1), "source_too_large"),
        (Limits(max_bytes=300), "source_too_large"),
        (Limits(max_cells=1), "source_too_large"),
    ],
)
async def test_locked_native_and_complete_plan(
    native: tuple[FileMeta, WorkerSnapshotSettings], limits: Limits, error: str | None
) -> None:
    meta, worker = native
    db = cast(Database, meta)
    target = Target()

    async def factory(tenant: object) -> Target:
        assert tenant == T
        return target

    reader = FileSourceReader(db, worker, limits=limits)
    coordinator = MasterSyncCoordinator(db, factory, reader)
    await coordinator.save(SPEC, U, {"type": "manual"})
    await coordinator.enqueue_run(T, U, M)
    ctx = JobContext(db, meta.job(), SYSTEM_CLOCK)
    if error is None:
        assert (await coordinator.handler(ctx))["source_rows"] == 2
        assert target.calls == 1
        assert "master_sync.source_read" in meta.audits
    else:
        with pytest.raises(JobFailed, match=error):
            await coordinator.handler(ctx)
        assert target.calls == 0
        assert "master_sync.source_read" not in meta.audits
    assert not (worker.data_dir / "tmp" / "worker" / str(T) / str(ctx.job.id)).exists()


@pytest.mark.asyncio
async def test_real_boundary_recheck_and_denials(
    native: tuple[FileMeta, WorkerSnapshotSettings],
) -> None:
    meta, worker = native
    db = cast(Database, meta)
    target = Target()

    async def factory(tenant: object) -> Target:
        assert tenant == T
        return target

    reader = FileSourceReader(db, worker)
    coordinator = MasterSyncCoordinator(db, factory, reader)
    await coordinator.save(SPEC, U, {"type": "manual"})
    await coordinator.enqueue_run(T, U, M)
    ctx = JobContext(db, meta.job(), SYSTEM_CLOCK)
    vm, ds, principal, _ = await coordinator._validate(SPEC, U, target)
    result = await reader.read_for_job(vm, principal, ctx)
    await reader.revalidate_for_job(vm, principal, result, ctx)
    with pytest.raises(MappingError, match="source_incomplete"):
        await reader.revalidate_for_job(vm, principal, replace(result, proof=None), ctx)
    with pytest.raises(MappingError, match="permission_denied"):
        await reader.read_for_job(vm, replace(principal, user_id=uuid4()), ctx)
    with pytest.raises(MappingError, match="mapping_changed"):
        await reader.read_for_job(vm, replace(principal, policy_version=99), ctx)
    with pytest.raises(MappingError, match="source_job_required"):
        await reader.read(vm, principal)
    with pytest.raises(MappingError, match="filter_not_verified"):
        await reader.verify_filter(ds, "true")
    assert not await reader.verify_filter(ds, "")
    meta.required_filters = ("code",)
    with pytest.raises(MappingError, match="filter_not_verified"):
        await reader.revalidate_for_job(vm, principal, result, ctx)
    meta.required_filters = ()
    meta.published = False
    with pytest.raises(MappingError, match="source_snapshot_changed"):
        await reader.revalidate_for_job(vm, principal, result, ctx)
    meta.published = True
    meta.lease = False
    with pytest.raises(LeaseLost):
        await reader.revalidate_for_job(vm, principal, result, ctx)
    meta.lease = True
    (meta.root / meta.path).chmod(0o400)
    with pytest.raises(MappingError, match="source_snapshot_changed"):
        await reader.revalidate_for_job(vm, principal, result, ctx)
    (meta.root / meta.path).chmod(0o600)
    with pytest.raises(MappingError, match="source_snapshot_changed"):
        await reader.revalidate_for_job(vm, principal, result, ctx)


def test_local_input_and_budget_limits(tmp_path: Path) -> None:
    for kwargs in (
        dict(max_rows=0),
        dict(max_bytes=True),
        dict(max_cells=100_001),
        dict(plan_bytes=16 * 1024 * 1024 + 1),
        dict(timeout_seconds=121),
    ):
        with pytest.raises(ValueError):
            Limits(**kwargs)
    with pytest.raises(EngineUnavailable):
        FileSourceReader(
            cast(Database, object()), WorkerSnapshotSettings(tmp_path, tmp_path, 256, 1, 256)
        )
    with pytest.raises(MappingError, match="filter_not_verified"):
        _supported(replace(VM, spec=replace(SPEC, filter_sql="true")))
    with pytest.raises(MappingError, match="source_type_unsupported"):
        _supported(replace(VM, source_columns={"code": "datetime"}))
    with pytest.raises(MappingError, match="source_timezone_unavailable"):
        _supported(
            replace(
                VM,
                spec=replace(
                    SPEC, fields=(replace(SPEC.fields[0], transform=Transform("parse_date")),)
                ),
            )
        )
    with pytest.raises(MappingError, match="source_too_large"):
        _supported(replace(VM, source_columns={}))
    value = uuid4()
    assert _value(value) == str(value)
    assert _value(None) is None and _value(Decimal("1.25")) == Decimal("1.25")
    assert _value(1.5) == 1.5
    with pytest.raises(MappingError, match="source_incomplete"):
        _value(Decimal("NaN"))
    with pytest.raises(MappingError, match="source_type_unsupported"):
        _value(float("inf"))


@pytest.mark.asyncio
async def test_cancellation_waits_for_owned_native_close(
    native: tuple[FileMeta, WorkerSnapshotSettings], monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import threading
    from collections.abc import Callable
    from uuid import UUID

    import duckdb

    from datafoundation.connect.master_sync import file_reader
    from datafoundation.engine.file_views import FileBinding, install_file_views

    meta, worker = native
    db = cast(Database, meta)
    target = Target()

    async def factory(tenant: object) -> Target:
        assert tenant == T
        return target

    reader = FileSourceReader(db, worker)
    coordinator = MasterSyncCoordinator(db, factory, reader)
    await coordinator.save(SPEC, U, {"type": "manual"})
    await coordinator.enqueue_run(T, U, M)
    ctx = JobContext(db, meta.job(), SYSTEM_CLOCK)
    vm, _, principal, _ = await coordinator._validate(SPEC, U, target)
    installed, release = threading.Event(), threading.Event()
    original = install_file_views

    def pause_after_install(
        cursor: duckdb.DuckDBPyConnection,
        tenant: UUID,
        bindings: tuple[FileBinding, ...],
        created: list[str],
        aborted: Callable[[], bool],
    ) -> None:
        original(cursor, tenant, bindings, created, aborted)
        installed.set()
        assert release.wait(5)

    monkeypatch.setattr(file_reader, "install_file_views", pause_after_install)
    work = asyncio.create_task(reader.read_for_job(vm, principal, ctx))
    try:
        assert await asyncio.to_thread(installed.wait, 5)
        ctx.lease_lost.set()
        work.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await work
    finally:
        release.set()
        if not work.done():
            work.cancel()
            with pytest.raises(asyncio.CancelledError):
                await work
    assert not (worker.data_dir / "tmp" / "worker" / str(T) / str(ctx.job.id)).exists()
    assert "master_sync.source_read" not in meta.audits and target.calls == 0


@pytest.mark.asyncio
async def test_audit_failure_and_oversized_physical_snapshot_fail_closed(
    native: tuple[FileMeta, WorkerSnapshotSettings],
) -> None:
    from datafoundation.connect.master_sync.file_reader import MAX_FILE_SNAPSHOT_BYTES

    meta, worker = native
    db = cast(Database, meta)
    target = Target()

    async def factory(tenant: object) -> Target:
        assert tenant == T
        return target

    reader = FileSourceReader(db, worker)
    coordinator = MasterSyncCoordinator(db, factory, reader)
    await coordinator.save(SPEC, U, {"type": "manual"})
    await coordinator.enqueue_run(T, U, M)
    ctx = JobContext(db, meta.job(), SYSTEM_CLOCK)
    vm, _, principal, _ = await coordinator._validate(SPEC, U, target)
    meta.fail_read_audit = True
    with pytest.raises(MappingError, match="audit_unavailable"):
        await reader.read_for_job(vm, principal, ctx)
    assert target.calls == 0 and "master_sync.source_read" not in meta.audits
    assert not (worker.data_dir / "tmp" / "worker" / str(T) / str(ctx.job.id)).exists()
    path = meta.root / meta.path
    path.chmod(0o600)
    with path.open("r+b") as file:
        file.truncate(MAX_FILE_SNAPSHOT_BYTES + 1)  # owned sparse invalid fixture
    path.chmod(0o444)
    with pytest.raises(MappingError, match="source_too_large"):
        await reader.read_for_job(vm, principal, ctx)
    assert target.calls == 0
