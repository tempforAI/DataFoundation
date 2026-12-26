"""Actual coordinator/ASGI against a deterministic store boundary; live PG separately required."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from datafoundation.api.app import create_app
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, load_settings
from datafoundation.connect.master_sync.coordinator import (
    MasterSyncCoordinator,
    SourceRead,
    parse_spec,
    schedule_document,
)
from datafoundation.connect.master_sync.execution import UpstreamError
from datafoundation.connect.master_sync.mapping import (
    MappingError,
    ValidatedMapping,
    mapping_document,
)
from datafoundation.connect.master_sync.routes import create_master_router
from datafoundation.jobs.errors import JobFailed, JobNotNeeded, JobRetry, LeaseLost
from datafoundation.jobs.queue import Job
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.policy.decision import DatasetSpec, PolicyPrincipal
from datafoundation.store import Database
from datafoundation.store.db import Row
from datafoundation.tenancy.features import FEATURE_SET
from datafoundation.tenancy.principal import Principal, Unauthenticated
from tests.connect.master_sync.test_master_sync import DOC, NOW, SPEC, D, M, T, U
from tests.connect.master_sync.test_repository_boundary import RecordedMeta
from tests.support.apptest import Client, StaticReadiness
from tests.support.env import base_env


class Meta(RecordedMeta):
    def __init__(self) -> None:
        super().__init__()
        self.saved: dict[str, object] | None = None
        self.run["status"] = "succeeded"
        self.lease = True
        self.identity = "owner"
        self.audits: list[str] = []
        self.dept = uuid4()

    @property
    def mid(self) -> UUID:
        return cast(UUID, self.saved["id"]) if self.saved is not None else M

    def job(self) -> Job:
        return Job(self.jid, T, "master_sync", M, {"run_id": str(self.rid)}, 1, 4, "fixture")

    async def fetchrow(self, sql: str, *args: object) -> Row | None:
        if "FROM df.master_sync_runs r JOIN" in sql:
            if args != (self.rid, M, self.jid, T) or self.saved is None:
                return None
            return dict(
                self.run,
                **{
                    k: self.saved[k]
                    for k in (
                        "enabled",
                        "owner_id",
                        "source_dataset_id",
                        "object_type",
                        "identity",
                        "fields",
                        "filter",
                        "delete_policy",
                        "batch_size",
                    )
                },
            )
        if "FROM df.master_sync_runs" in sql:
            return self.run if args == (self.rid, M, self.jid) else None
        if "FROM df.master_syncs" in sql:
            return self.saved if args == (self.mid,) else None
        if "FROM df.tenants" in sql:
            return dict(policy_version=1, org_authz_version=1, status="active", fresh=True)
        if "FROM df.org_snapshots" in sql:
            return dict(authz_version=1, timezone="UTC", fresh=True)
        if "FROM df.org_members" in sql:
            return (
                dict(identity=self.identity, status="active", department_id=self.dept)
                if args == (U,)
                else None
            )
        raise AssertionError(sql)

    async def fetch(self, sql: str, *args: object) -> list[Row]:
        if "FROM df.master_sync_state" in sql:
            return await super().fetch(sql, *args)
        if "FROM df.master_syncs s ORDER BY" in sql:
            if self.saved is None:
                return []
            run = self.run if self.run.get("master_sync_id") == self.mid else None
            return [dict(self.saved, last_run=run)]
        if "FROM df.master_sync_runs" in sql:
            return [self.run]
        if "FROM df.master_sync_problems" in sql:
            return [
                dict(
                    row_number=1,
                    identity_value="",
                    property="code",
                    code="identity_incomplete",
                    message="identity_incomplete",
                )
            ]
        if "FROM df.master_syncs" in sql:
            return [self.saved] if self.saved else []
        if "FROM df.org_departments" in sql:
            return [dict(id=self.dept, parent_id=None, code="D", name="Department")]
        if "FROM df.org_members" in sql:
            return [dict(id=U, email="member@example.test")]
        if "FROM df.org_member_roles" in sql or "FROM df.feature_grants" in sql:
            return []
        if "FROM df.user_attributes" in sql or "FROM df.grants" in sql:
            return []
        if "FROM df.datasets" in sql:
            return [
                dict(
                    id=D,
                    space="raw",
                    name="assets",
                    kind="lake",
                    origin="upload",
                    native_physical=None,
                    last_snapshot_id=None,
                )
            ]
        if "FROM df.dataset_columns" in sql:
            return [
                dict(
                    id=uuid4(),
                    dataset_id=D,
                    name=k,
                    source_column="",
                    engine_type="VARCHAR",
                    sensitivity="public",
                    mask_fn=None,
                    semantic_type=None,
                    is_system=False,
                    removed_at=None,
                )
                for k in ("code", "name")
            ]
        raise AssertionError(sql)

    async def fetchval(self, sql: str, *args: object) -> object:
        if "FROM df.df_jobs" in sql:
            return args[0] if "FOR SHARE" in sql and self.lease else self.lease
        if "INSERT INTO df.df_jobs" in sql:
            self.jid = uuid4()
            return self.jid
        if "INSERT INTO df.audit_log" in sql:
            self.audits.append(str(args[4]))
            return uuid4()
        if "SELECT count(*) FROM df.master_sync_runs" in sql:
            return 1 if self.run.get("master_sync_id") == self.mid else 0
        if "SELECT count(*) FROM df.master_syncs" in sql:
            return 1 if self.saved is not None else 0
        if "SELECT EXISTS(SELECT 1 FROM df.master_sync_runs" in sql:
            if "status IN" in sql:
                return self.run["status"] in {"queued", "running"}
            return args == (self.rid, self.mid)
        if "SELECT timezone" in sql:
            return "UTC"
        raise AssertionError(sql)

    async def execute(self, sql: str, *args: object) -> str:
        if "INSERT INTO df.master_syncs" in sql or "UPDATE df.master_syncs SET name" in sql:
            names = (
                "id",
                "tenant_id",
                "key",
                "name",
                "source_dataset_id",
                "object_type",
                "identity",
                "fields",
                "filter",
                "schedule",
                "delete_policy",
                "batch_size",
                "enabled",
                "owner_id",
            )
            self.saved = dict(
                zip(names, args[:14], strict=True),
                state="ok",
                invalid_reason=None,
                last_run=None,
                created_by=U,
                created_at=NOW,
                updated_at=NOW,
            )
        elif "INSERT INTO df.master_sync_runs" in sql:
            self.rid = cast(UUID, args[0])
            self.run = dict(
                id=self.rid,
                job_id=self.jid,
                status="queued",
                master_sync_id=args[2],
                full_reconcile=args[3],
                problems_count=0,
                checkpoint=None,
                source_fingerprint=None,
                trigger="manual",
                source_rows=0,
                invalid_rows=0,
                duplicate_rows=0,
                unchanged_skipped=0,
                sent=0,
                created=0,
                updated=0,
                unchanged_by_target=0,
                failed=0,
                missing_in_source=0,
                marked_deleted=0,
                requested_by=U,
                started_at=None,
                finished_at=None,
                created_at=NOW,
                error_code="",
                error_message="",
            )
        elif "UPDATE df.master_sync_runs SET status='running'" in sql:
            self.run["status"] = "running"
        elif "UPDATE df.master_sync_runs SET status='failed'" in sql:
            self.run["status"] = "failed"
        elif "UPDATE df.master_sync_runs SET status=$2" in sql:
            self.run["status"] = args[1]
        elif "UPDATE df.master_syncs SET state='invalid'" in sql:
            if self.saved is not None:
                self.saved["state"] = "invalid"
        elif "DELETE FROM df.master_syncs" in sql:
            self.saved = None
        else:
            return await super().execute(sql, *args)
        return "OK"


class FixedMeta(Meta):
    def __init__(self) -> None:
        super().__init__()
        self.columns: list[Row] = [
            dict(
                id=uuid4(),
                dataset_id=D,
                name=k,
                source_column="",
                engine_type="VARCHAR",
                sensitivity="public",
                mask_fn=None,
                semantic_type=None,
                is_system=False,
                removed_at=None,
            )
            for k in ("code", "name")
        ]

    async def fetch(self, sql: str, *args: object) -> list[Row]:
        if "FROM df.dataset_columns" in sql:
            return self.columns
        return await super().fetch(sql, *args)


class Target:
    def __init__(self) -> None:
        self.error: UpstreamError | None = None
        self.seq = 1
        self.calls = 0

    async def ontology(self) -> Mapping[str, object]:
        return {"seq": self.seq, "doc": DOC}

    async def upsert(
        self, object_key: str, match: str, records: tuple[Mapping[str, object], ...]
    ) -> Mapping[str, object]:
        self.calls += 1
        if self.error:
            raise self.error
        return {
            "summary": {"created": len(records), "updated": 0, "unchanged": 0, "failed": 0},
            "results": [
                {"index": i, "status": "created", "id": str(uuid4()), "version": 1}
                for i in range(len(records))
            ],
        }


class Source:
    def __init__(self) -> None:
        self.complete = True

    async def verify_filter(self, dataset: DatasetSpec, expression: str) -> frozenset[str]:
        return frozenset({"name"})

    async def read(self, mapping: ValidatedMapping, owner: PolicyPrincipal) -> SourceRead:
        return SourceRead(T, D, [{"code": "x", "name": "Y"}], "UTC", self.complete)


def setup() -> tuple[MasterSyncCoordinator, FixedMeta, Source, Target]:
    meta, source, target = FixedMeta(), Source(), Target()

    async def factory(tenant: UUID) -> Target:
        assert tenant == T
        return target

    return MasterSyncCoordinator(cast(Database, meta), factory, source), meta, source, target


@pytest.mark.asyncio
async def test_job_and_current_owner_boundary() -> None:
    service, meta, source, target = setup()
    spec = SPEC
    assert await service.save(spec, U, {"type": "manual"}) == M
    await service.save(spec, U, {"type": "manual"}, update=True)
    result = await service.enqueue_run(T, U, M)
    assert result.job_id == meta.jid
    with pytest.raises(MappingError, match="master_sync_running"):
        await service.enqueue_run(T, U, M)
    with pytest.raises(MappingError, match="master_sync_running"):
        await service.save(spec, U, {"type": "manual"}, update=True)
    registry = Registry()
    service.register(registry)
    assert registry.get("master_sync") is not None
    ctx = JobContext(cast(Database, meta), meta.job(), SYSTEM_CLOCK)
    assert (await service.handler(ctx))["source_rows"] == 1
    assert meta.run["status"] == "succeeded" and len(meta.state) == 1
    assert target.calls == 1
    await service.enqueue_run(T, U, M)
    meta.lease = False
    with pytest.raises(LeaseLost):
        await service.handler(JobContext(cast(Database, meta), meta.job(), SYSTEM_CLOCK))
    meta.lease = True
    source.complete = False
    with pytest.raises(JobFailed, match="source_incomplete"):
        await service.handler(JobContext(cast(Database, meta), meta.job(), SYSTEM_CLOCK))
    assert str(meta.run["status"]) == "failed"
    await service.enqueue_run(T, U, M)
    source.complete = True
    meta.identity = "member"
    with pytest.raises(JobFailed, match="permission_denied"):
        await service.handler(JobContext(cast(Database, meta), meta.job(), SYSTEM_CLOCK))
    assert target.calls == 1
    with pytest.raises(MappingError, match="permission_denied"):
        await service.enqueue_run(T, U, M)


@pytest.mark.asyncio
async def test_terminal_remote_errors_and_followup() -> None:
    service, meta, _source, target = setup()
    await service.save(SPEC, U, {"type": "manual"})
    await service.enqueue_run(T, U, M, full=True)
    target.error = UpstreamError(403, "permission_denied")
    with pytest.raises(JobFailed, match="permission_denied"):
        await service.handler(JobContext(cast(Database, meta), meta.job(), SYSTEM_CLOCK))
    assert str(meta.run["status"]) == "failed"
    # A terminal unclassified remote result does not advance state.
    await service.enqueue_run(T, U, M)
    target.error = UpstreamError(401, "remote_failure")
    ctx = JobContext(cast(Database, meta), meta.job(), SYSTEM_CLOCK)
    with pytest.raises(JobRetry):
        await service.handler(ctx)
    await service.followup(cast(Any, meta), ctx, "failed")
    assert str(meta.run["status"]) == "failed"
    with pytest.raises(JobNotNeeded):
        await service.handler(ctx)
    malformed = JobContext(
        cast(Database, meta), Job(meta.jid, T, "master_sync", M, {}, 1, 4, "fixture"), SYSTEM_CLOCK
    )
    with pytest.raises(JobFailed):
        await service.handler(malformed)


def auth(session: str = "owner", csrf: bool = True) -> dict[str, Any]:
    return {
        "cookies": {"df_session": session, "df_csrf": "csrf"},
        "headers": {"X-CSRF-Token": "csrf"} if csrf else {},
    }


def test_real_asgi_router_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    service, meta, _source, _target = setup()

    async def resolve(_db: Database, session: str) -> Principal:
        if session not in {"owner", "member"}:
            raise Unauthenticated
        return Principal(
            T,
            "Tenant",
            "active",
            uuid4(),
            U,
            "Actor",
            "",
            session,
            frozenset(),
            FEATURE_SET if session == "owner" else frozenset(),
            None,
            NOW + timedelta(hours=1),
        )

    monkeypatch.setattr("datafoundation.api.routes.resolve_session", resolve)
    settings = load_settings(base_env(DF_PUBLIC_URL="http://df.test"), Role.SERVER)
    client = Client(
        create_app(
            settings,
            cast(Database, meta),
            StaticReadiness(),
            routers=[create_master_router(service)],
        )
    )
    body = {
        "key": "assets",
        "name": "Assets",
        "source_dataset_id": str(D),
        "object_type": "item",
        "identity": {"mode": "identity", "parts": [{"property": "code", "column": "code"}]},
        "fields": [{"property": "name", "column": "name"}],
        "schedule": {"type": "manual"},
        "enabled": True,
    }
    try:
        assert client.post("/api/v1/master-syncs", json=body).status_code == 401
        assert client.post("/api/v1/master-syncs", json=body, **auth("member")).status_code == 403
        dynamic_app = create_app(
            settings, cast(Database, meta), StaticReadiness(), routers=[create_master_router()]
        )
        dynamic = Client(dynamic_app)
        try:
            assert dynamic.get("/api/v1/master-syncs", **auth()).json()["total"] == 0
            absent = dynamic.post("/api/v1/master-syncs", json=body, **auth())
            assert absent.status_code == 409 and absent.json()["error"]["code"] == "worker_required"
            dynamic_app.state.master_sync_coordinator = service
            dynamic_app.state.master_sync_available = lambda: False
            unavailable = dynamic.post("/api/v1/master-syncs", json=body, **auth())
            assert unavailable.status_code == 409 and meta.saved is None
        finally:
            dynamic.close()
        made = client.post("/api/v1/master-syncs", json=body, **auth())
        assert made.status_code == 201, made.text
        mid = made.json()["id"]
        assert "tenant_id" not in made.json() and "checkpoint" not in made.json()
        assert made.json()["fields"][0] == {"property": "name", "column": "name"}
        dynamic = Client(dynamic_app)
        try:
            assert dynamic.get(f"/api/v1/master-syncs/{mid}", **auth()).status_code == 200
            assert (
                dynamic.post(f"/api/v1/master-syncs/{mid}/run", json={}, **auth()).status_code
                == 409
            )
            assert dynamic.delete(f"/api/v1/master-syncs/{mid}", **auth()).status_code == 409

            async def actual_ready() -> bool:
                return True

            dynamic_app.state.master_sync_available = actual_ready
            edit_ready = {k: v for k, v in body.items() if k != "key"}
            assert (
                dynamic.request(
                    "PUT", f"/api/v1/master-syncs/{mid}", json=edit_ready, **auth()
                ).status_code
                == 200
            )
        finally:
            dynamic.close()
        assert client.get("/api/v1/master-syncs", **auth()).json()["total"] == 1
        assert client.get(f"/api/v1/master-syncs/{mid}", **auth()).status_code == 200
        assert client.get(f"/api/v1/master-syncs/{uuid4()}", **auth()).status_code == 404
        edited = {k: v for k, v in body.items() if k != "key"}
        assert (
            client.request("PUT", f"/api/v1/master-syncs/{mid}", json=edited, **auth()).status_code
            == 200
        )
        assert (
            client.post(
                "/api/v1/master-syncs",
                json=body | {"schedule": {"type": "cron", "cron": "* * * * *", "timezone": "UTC"}},
                **auth(),
            ).status_code
            == 422
        )
        queued = client.post(f"/api/v1/master-syncs/{mid}/run", json={}, **auth())
        assert queued.status_code == 202
        assert client.delete(f"/api/v1/master-syncs/{mid}", **auth()).status_code == 409
        runs = client.get(f"/api/v1/master-syncs/{mid}/runs", **auth())
        assert runs.status_code == 200
        assert "checkpoint" not in runs.json()["items"][0]
        assert "source_fingerprint" not in runs.json()["items"][0]
        assert "tenant_id" not in runs.json()["items"][0]
        csv = client.get(f"/api/v1/master-syncs/{mid}/runs/{meta.rid}/problems.csv", **auth())
        assert csv.status_code == 200 and csv.content.startswith(b"\xef\xbb\xbf")
        meta.run["status"] = "succeeded"
        assert client.delete(f"/api/v1/master-syncs/{mid}", **auth()).status_code == 204
    finally:
        client.close()


def test_parse_and_schedule() -> None:
    spec = SPEC
    doc = mapping_document(spec)
    row = doc | {
        "id": spec.id,
        "key": spec.key,
        "name": spec.name,
        "source_dataset_id": D,
        "object_type": "item",
        "owner_id": U,
        "enabled": True,
    }
    assert parse_spec(row, T) == SPEC
    invalid_inputs: tuple[Mapping[str, object], ...] = (
        {"identity": {}},
        {"fields": [{"property": "name"}]},
        {"fields": [{"property": "name", "column": 3}]},
        {"delete_policy": {"mode": "wrong"}},
    )
    for invalid in invalid_inputs:
        with pytest.raises(MappingError):
            parse_spec(row | dict(invalid), T)
    assert schedule_document({"type": "manual"}, NOW, 60) == {"type": "manual"}
    assert schedule_document({"type": "cron", "cron": "0 2 * * *", "timezone": "UTC"}, NOW, 60)
    with pytest.raises(MappingError):
        schedule_document({"type": "cron", "cron": "bad", "timezone": "UTC"}, NOW, 60)


@pytest.mark.asyncio
async def test_managed_job_target_closes_once_on_success_failure_and_cancel() -> None:
    import asyncio
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    shared, meta, source, old_target = setup()
    await shared.save(SPEC, U, {"type": "manual"})
    managed = Target()
    opened: list[UUID] = []
    closed: list[UUID] = []

    @asynccontextmanager
    async def factory(tenant: UUID) -> AsyncIterator[Target]:
        opened.append(tenant)
        try:
            yield managed
        finally:
            closed.append(tenant)

    worker = MasterSyncCoordinator(cast(Database, meta), None, source, managed_targets=factory)
    with pytest.raises(MappingError, match="zens_unavailable"):
        await worker.save(SPEC, U, {"type": "manual"}, update=True)
    await shared.enqueue_run(T, U, M)
    assert (await worker.handler(JobContext(cast(Database, meta), meta.job(), SYSTEM_CLOCK)))[
        "source_rows"
    ] == 1
    assert opened == closed == [T] and managed.calls == 1 and old_target.calls == 0

    await shared.enqueue_run(T, U, M)
    source.complete = False
    with pytest.raises(JobFailed, match="source_incomplete"):
        await worker.handler(JobContext(cast(Database, meta), meta.job(), SYSTEM_CLOCK))
    assert opened == closed == [T, T] and managed.calls == 1

    source.complete = True
    managed.error = UpstreamError(403, "permission_denied")
    await shared.enqueue_run(T, U, M, full=True)
    with pytest.raises(JobFailed, match="permission_denied"):
        await worker.handler(JobContext(cast(Database, meta), meta.job(), SYSTEM_CLOCK))
    assert opened == closed == [T, T, T]

    started = asyncio.Event()

    class BlockingSource(Source):
        async def read(self, mapping: ValidatedMapping, owner: PolicyPrincipal) -> SourceRead:
            started.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    await shared.enqueue_run(T, U, M)
    cancel_worker = MasterSyncCoordinator(
        cast(Database, meta), None, BlockingSource(), managed_targets=factory
    )
    task = asyncio.create_task(
        cancel_worker.handler(JobContext(cast(Database, meta), meta.job(), SYSTEM_CLOCK))
    )
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert opened == closed == [T, T, T, T]


@pytest.mark.asyncio
async def test_managed_close_error_does_not_mark_run_succeeded() -> None:
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    shared, meta, source, target = setup()
    await shared.save(SPEC, U, {"type": "manual"})
    await shared.enqueue_run(T, U, M)

    @asynccontextmanager
    async def factory(tenant: UUID) -> AsyncIterator[Target]:
        assert tenant == T
        try:
            yield target
        finally:
            raise UpstreamError(503, "zens_unavailable")

    worker = MasterSyncCoordinator(cast(Database, meta), None, source, managed_targets=factory)
    with pytest.raises(JobRetry, match="zens_unavailable"):
        await worker.handler(JobContext(cast(Database, meta), meta.job(), SYSTEM_CLOCK))
    assert target.calls == 1 and len(meta.state) == 1
    assert meta.run["status"] == "running"
