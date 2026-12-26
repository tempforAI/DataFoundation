"""Actual locked native worker lifetime remains charged through async timeout."""

from __future__ import annotations

import asyncio
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.engine.factory import SnapshotSpec
from datafoundation.engine.worker import await_owned_thread, worker_snapshot
from datafoundation.jobs.executor import Executor
from datafoundation.jobs.queue import Job
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.store import Database


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("08:S-35")
async def test_executor_timeout_never_releases_native_worker_slot(tmp_path: Path) -> None:
    tenant, job = uuid4(), uuid4()
    ext = tmp_path / "extensions"
    ext.mkdir()
    (tmp_path / "files" / str(tenant)).mkdir(parents=True)
    parent = tmp_path / "tmp" / "worker" / str(tenant)
    parent.mkdir(parents=True)
    spec = SnapshotSpec(tmp_path, ext, tenant, role="worker", job_id=job, memory_mib=256)
    started, release = threading.Event(), threading.Event()

    def actual_native() -> int:
        with worker_snapshot(spec) as con:
            assert con.execute("SELECT 42").fetchone() == (42,)
            started.set()
            assert release.wait(3)
            assert con.execute("SELECT 7").fetchone() == (7,)
            return 7

    async def handler(ctx: JobContext) -> dict[str, Any]:
        return {"rows": await await_owned_thread(actual_native)}

    registry = Registry()
    registry.register("file_ingest", handler, timeout=timedelta(seconds=0.1))
    entry = registry.get("file_ingest")
    assert entry is not None
    ctx = JobContext(
        cast(Database, object()),
        Job(job, tenant, "file_ingest", None, {}, 1, 1, "fixture"),
        SYSTEM_CLOCK,
    )
    pending = asyncio.create_task(Executor._call(ctx, entry))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        await asyncio.sleep(0.2)
        assert not pending.done()  # ordinary to_thread returns immediately on timeout
        assert (parent / str(job)).is_dir()
    finally:
        release.set()
    with pytest.raises(TimeoutError):
        await pending
    assert not (parent / str(job)).exists()


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("08:S-35")
async def test_repeated_native_cancel_and_late_exception_retains_slot() -> None:
    entered, release = threading.Event(), threading.Event()

    def fail() -> None:
        entered.set()
        assert release.wait(3)
        raise ValueError("synthetic")

    pending = asyncio.create_task(await_owned_thread(fail))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        pending.cancel()
        await asyncio.sleep(0.01)
        pending.cancel()
        await asyncio.sleep(0.01)
        assert not pending.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
