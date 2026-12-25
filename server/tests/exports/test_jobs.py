"""Queue/export control-plane fault injection with real native stream execution."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.gateway.exports import jobs
from datafoundation.gateway.exports.files import MAX_BYTES, MAX_ROWS, write_csv
from datafoundation.gateway.exports.repository import ExportAdmission
from datafoundation.gateway.registry import TrustedCatalogRegistry
from datafoundation.gateway.rewrite import GatewayError, rewrite
from datafoundation.gateway.service import QueryService
from datafoundation.jobs.errors import JobFailed, JobNotNeeded, LeaseLost
from datafoundation.jobs.queue import Job
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.policy.decision import PolicyPrincipal
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Database, Tx
from tests.gateway.test_execution_unit import TENANT, USER, MemoryDB, MemoryTx, P
from tests.gateway.test_execution_unit import harness as harness


class JobTx(MemoryTx):
    def __init__(self) -> None:
        super().__init__()
        self.lease = True
        self.export: dict[str, Any] | None = {
            "requested_by": USER,
            "spec": json.dumps({"sql": "SELECT 1", "session_id": str(P.session_id)}),
            "request_id": uuid4(),
            "status": "queued",
            "format": "csv",
        }
        self.outcomes: list[str] = []
        self.audit_error = False
        self.member_present = True
        self.queue: UUID | None = uuid4()

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        if "SELECT requested_by,spec::text" in sql:
            return dict(self.export) if self.export is not None else None
        if "SELECT m.name,m.email" in sql:
            if not self.member_present:
                return None
            return dict(
                name=P.name,
                email=P.email,
                identity=P.identity,
                tenant_name=P.tenant_name,
                status=P.tenant_status,
                absolute_expires_at=P.session_expires_at,
                feature=self.feature,
            )
        return await super().fetchrow(sql, *args)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "SELECT true FROM df.df_jobs" in sql:
            return self.lease
        if "INSERT INTO df.df_jobs" in sql:
            return self.queue
        if "INSERT INTO df.audit_log" in sql:
            if self.audit_error:
                raise RuntimeError("private audit failure")
            return uuid4()
        return await super().fetchval(sql, *args)

    async def execute(self, sql: str, *args: Any) -> str:
        if "INSERT INTO df.exports" in sql:
            self.outcomes.append("queued")
            return "OK"
        if "UPDATE df.exports" in sql:
            if "status='running'" in sql and self.export is not None:
                self.export["status"] = "running"
            self.outcomes.append(sql)
            return "OK"
        return await super().execute(sql, *args)


@pytest.fixture
def context(tmp_path: Path) -> tuple[JobTx, JobContext, WorkerSnapshotSettings]:
    tx = JobTx()
    db = cast(Database, MemoryDB(tx))
    ctx = JobContext(
        db, Job(uuid4(), TENANT, "export_run", uuid4(), {}, 1, 1, "synthetic"), SYSTEM_CLOCK
    )
    tmp_path = tmp_path / "export-worker"
    (tmp_path / "files" / str(TENANT)).mkdir(parents=True)
    (tmp_path / "tmp" / "worker" / str(TENANT)).mkdir(parents=True)
    ext = tmp_path / "extensions"
    ext.mkdir()
    return tx, ctx, WorkerSnapshotSettings(tmp_path, ext, 256, 2, 512)


async def _policy(*args: Any) -> Snapshot:
    return Snapshot(
        PolicyPrincipal(TENANT, "member", "sql", USER, authz_version=1, policy_version=1), (), ()
    )


async def _entries(*args: Any) -> tuple[dict[str, Any], list[Any], list[Any]]:
    return {}, [], []


@pytest.fixture
def patched(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobs, "load_snapshot_tx", _policy)
    monkeypatch.setattr(jobs, "collect_file_entries", _entries)


@pytest.mark.parametrize(
    "raw", ['{"export":3}', '{"export":{"max_rows":0}}', '{"export":{"max_bytes":true}}']
)
def test_invalid_bounds(raw: str) -> None:
    with pytest.raises(GatewayError, match="policy_error"):
        jobs._bounds(raw)
    assert jobs._bounds(None) == (MAX_ROWS, MAX_BYTES, 300)
    assert jobs._bounds('{"export":{"max_rows":2,"timeout_seconds":10}}') == (2, MAX_BYTES, 10)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("07:D-31")
async def test_submit_atomic_audit_and_denial(
    harness: tuple[QueryService, MemoryTx, TrustedCatalogRegistry],
    context: tuple[JobTx, JobContext, WorkerSnapshotSettings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _, _ = harness
    tx, ctx, _ = context
    monkeypatch.setattr(service, "db", ctx.db)
    deny = False

    async def admit(*args: Any) -> ExportAdmission:
        if deny:
            raise GatewayError("dataset_export_forbidden", "denied")
        snap = await _policy()
        plan = rewrite("SELECT 1", {}, snap.principal, (), datetime.now(UTC), purpose="export")
        return ExportAdmission(plan, P.session_id, 1, 1)

    monkeypatch.setattr(jobs, "authorize_query_export", admit)
    request = uuid4()
    queued = await jobs.submit_query_csv(service, P, "SELECT 1", request)
    assert queued.job_id == tx.queue and tx.outcomes == ["queued"]
    deny = True
    with pytest.raises(GatewayError, match="dataset_export_forbidden"):
        await jobs.submit_query_csv(service, P, "SELECT 1", request)
    assert len(tx.audit) == 1 and "denied" in tx.audit[-1]
    tx.audit_fail = True
    with pytest.raises(GatewayError, match="audit_unavailable"):
        await jobs.submit_query_csv(service, P, "SELECT 1", request)
    tx.audit_fail = False
    deny = False
    tx.queue = None
    with pytest.raises(GatewayError, match="internal_error"):
        await jobs.submit_query_csv(service, P, "SELECT 1", request)
    tx.queue = uuid4()
    tx.audit_error = True
    with pytest.raises(GatewayError, match="audit_unavailable"):
        await jobs.submit_query_csv(service, P, "SELECT 1", request)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("07:D-31")
async def test_worker_real_native_success_and_stale_lease(
    context: tuple[JobTx, JobContext, WorkerSnapshotSettings], patched: None
) -> None:
    tx, ctx, config = context
    registry = Registry()
    jobs.register_export(registry, config)
    entry = registry.get("export_run")
    assert entry is not None and entry.followup is not None
    result = await entry.handler(ctx)
    assert result is not None and result["rows"] == 1
    assert any("status='succeeded'" in item for item in tx.outcomes)
    assert "ok" in tx.audit[-1]
    await entry.followup(cast(Tx, tx), ctx, "failed")
    assert any("status='failed'" in item for item in tx.outcomes)
    tx.lease = False
    with pytest.raises(LeaseLost):
        await entry.handler(ctx)
    tx.lease = True
    tx.export = None
    with pytest.raises(JobNotNeeded):
        await entry.handler(ctx)
    bad = replace(ctx.job, target_id=None)
    with pytest.raises(JobFailed, match="invalid_export_job"):
        await entry.handler(JobContext(ctx.db, bad, ctx.clock))


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("07:D-31")
async def test_worker_policy_or_audit_fail_closed_after_native(
    context: tuple[JobTx, JobContext, WorkerSnapshotSettings],
    patched: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tx, ctx, config = context
    registry = Registry()
    jobs.register_export(registry, config)
    entry = registry.get("export_run")
    assert entry is not None
    calls = 0

    async def changed(*args: Any) -> Snapshot:
        nonlocal calls
        calls += 1
        snap = await _policy()
        return replace(snap, principal=replace(snap.principal, policy_version=calls))

    monkeypatch.setattr(jobs, "load_snapshot_tx", changed)
    with pytest.raises(JobFailed, match="permission_denied"):
        await entry.handler(ctx)
    assert not list(config.data_dir.glob("incoming/*/exports/*.csv"))
    assert "denied" in tx.audit[-1]
    monkeypatch.setattr(jobs, "load_snapshot_tx", _policy)
    tx.audit_fail = True
    with pytest.raises(JobFailed, match="audit_unavailable"):
        await entry.handler(ctx)
    assert not list(config.data_dir.glob("incoming/*/exports/*.csv"))
    tx.audit_fail = False
    tx.member_present = False
    with pytest.raises(JobFailed, match="unauthorized"):
        await entry.handler(ctx)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("15:V-27")
async def test_worker_native_slot_waits_for_cancel_cleanup(
    context: tuple[JobTx, JobContext, WorkerSnapshotSettings],
    patched: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    tx, ctx, config = context
    prepared = await jobs._prepare(
        cast(Tx, tx), ctx, config.data_dir, USER, P.session_id, "SELECT 1"
    )
    started = threading.Event()
    released = threading.Event()

    def slow(*args: Any, **kwargs: Any) -> Any:
        started.set()
        assert kwargs["cancel"].wait(3)
        assert released.wait(3)
        return write_csv(config.data_dir, TENANT, ["a"], [(1,)])

    monkeypatch.setattr(jobs, "stream_worker_csv", slow)
    task = asyncio.create_task(jobs._run_owned(ctx, config, prepared))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
    finally:
        released.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not list(config.data_dir.glob("incoming/*/exports/*.csv"))


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("07:D-31")
async def test_worker_format_metadata_changed_discards_native_artifact(
    context: tuple[JobTx, JobContext, WorkerSnapshotSettings],
    patched: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tx, ctx, config = context
    assert tx.export is not None
    tx.export["format"] = "xlsx"
    registry = Registry()
    jobs.register_export(registry, config)
    entry = registry.get("export_run")
    assert entry is not None
    original = jobs._run_owned

    async def mutate(*args: Any) -> Any:
        artifact = await original(*args)
        assert artifact.relative.endswith(".xlsx")
        assert tx.export is not None
        tx.export["format"] = "csv"
        return artifact

    monkeypatch.setattr(jobs, "_run_owned", mutate)
    with pytest.raises(JobFailed, match="permission_denied"):
        await entry.handler(ctx)
    assert "denied" in tx.audit[-1]
    assert not list(config.data_dir.glob("incoming/*/exports/*.xlsx"))


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("08:S-09")
async def test_embedded_job_sees_real_server_registry_and_final_generation(
    harness: tuple[QueryService, MemoryTx, TrustedCatalogRegistry],
    context: tuple[JobTx, JobContext, WorkerSnapshotSettings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datafoundation.gateway.file_publisher import FileCatalogPublisher
    from tests.gateway.test_execution_unit import DS, GRANT

    service, _, registry = harness
    tx, ctx, _ = context
    service.db = ctx.db
    assert tx.export is not None
    tx.export["spec"] = json.dumps(
        {"sql": "SELECT id FROM raw.orders", "session_id": str(P.session_id)}
    )
    with pytest.raises(GatewayError, match="engine_unavailable"):
        jobs.register_embedded_export(Registry(), service)
    publisher = FileCatalogPublisher(registry)

    async def refresh(*args: Any) -> None:
        # Real immutable-file publication itself is exercised in the PG gate.
        # This fixture already owns its true synthetic server cache relation.
        return None

    monkeypatch.setattr(publisher, "refresh", refresh)
    service.publisher = publisher

    async def policy(*args: Any) -> Snapshot:
        return Snapshot(
            PolicyPrincipal(TENANT, "member", "sql", USER, authz_version=1, policy_version=1),
            (replace(GRANT, actions=frozenset({"discover", "query", "export"})),),
            (DS,),
        )

    monkeypatch.setattr(jobs, "load_snapshot_tx", policy)
    jobs_registry = Registry()
    jobs.register_embedded_export(jobs_registry, service)
    entry = jobs_registry.get("export_run")
    assert entry is not None
    result = await entry.handler(ctx)
    assert result is not None and result["rows"] == 1
    assert registry.runtime.cache.live_memory_mib == 512
    assert "ok" in tx.audit[-1]
    assert not (registry.runtime.data_dir / "tmp").exists()
    # Real embedded native output must be discarded if the active generation
    # changes before its final audited publication transaction.
    original = jobs._run_embedded_owned

    async def change_generation(*args: Any) -> Any:
        artifact = await original(*args)
        registry.publish(TENANT, 2, registry.snapshot(TENANT).entries)
        return artifact

    monkeypatch.setattr(jobs, "_run_embedded_owned", change_generation)
    before = len(list(registry.runtime.data_dir.glob("incoming/*/exports/*.csv")))
    with pytest.raises(JobFailed, match="permission_denied"):
        await entry.handler(ctx)
    assert len(list(registry.runtime.data_dir.glob("incoming/*/exports/*.csv"))) == before
    assert "denied" in tx.audit[-1]
    prepared = await jobs._prepare(
        cast(Tx, tx),
        ctx,
        registry.runtime.data_dir,
        USER,
        P.session_id,
        "SELECT id FROM raw.orders",
        shared=service,
    )
    with pytest.raises(GatewayError, match="engine_unavailable"):
        await jobs._run_embedded_owned(ctx, service, replace(prepared, generation=None))
