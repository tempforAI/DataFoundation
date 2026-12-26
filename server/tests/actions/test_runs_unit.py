from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from datafoundation.actions import runs
from datafoundation.actions.params import ActionFailure
from datafoundation.actions.runs import Actions, Caller, Outcome, Preview
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Secret
from datafoundation.jobs.errors import JobFailed, LeaseLost
from datafoundation.jobs.queue import Job
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.policy.decision import PolicyError
from datafoundation.store import Database, Row, Tx
from tests.support.env import random_key
from tests.support.source_epoch import legacy_epoch_rows
from tests.test_key_epoch_db import _canary, _row

TENANT, USER, ACTION, SOURCE = (UUID(int=i) for i in range(1, 5))
NOW = datetime(2026, 12, 24, tzinfo=UTC)
CALLER = Caller(TENANT, USER, "web", uuid4())
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["x"],
    "properties": {"x": {"type": "string", "maxLength": 20, "x-df-sensitive": True}},
}


class MemoryTx:
    def __init__(self) -> None:
        self.action: dict[str, Any] | None = {
            "id": ACTION,
            "key": "test",
            "source_id": SOURCE,
            "params_schema": json.dumps(SCHEMA),
            "target": '{"kind":"http","write_endpoint":"send"}',
            "confirm_template": "Confirm {{params.x}}",
            "idempotency_key_template": "",
            "version": 1,
            "irreversible": True,
            "source_config_version": 1,
            "enabled": True,
            "agent_enabled": True,
            "lifecycle": "enabled",
            "allow_actions": True,
            "timeout_seconds": 10,
            "max_affected_rows": None,
        }
        self.runs: dict[UUID, dict[str, Any]] = {}
        self.secrets: dict[UUID, dict[str, Any]] = {}
        self.epoch_rows: list[dict[str, Any]] = []
        self.allowed = True
        self.lease = True
        self.now = NOW
        self.job: UUID | None = uuid4()
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        if "FROM df.actions" in sql:
            return self.action
        if "FROM df.sealed_secrets" in sql:
            return self.secrets.get(args[0])
        if (
            "SELECT * FROM df.action_runs" in sql
            or "SELECT channel,turn_id,agent_key FROM df.action_runs" in sql
        ):
            return self.runs.get(args[0])
        if "INSERT INTO df.action_runs" in sql:
            (
                run,
                tenant,
                action,
                key,
                version,
                channel,
                user,
                masked,
                secret,
                turn,
                agent,
                trial,
                idem,
                previewable,
                affected,
                digest,
                request,
                zens,
            ) = args
            row = {
                "id": run,
                "tenant_id": tenant,
                "action_id": action,
                "action_key": key,
                "action_version": version,
                "channel": channel,
                "requested_by": user,
                "params_masked": masked,
                "params_secret_id": secret,
                "turn_id": turn,
                "agent_key": agent,
                "trial": trial,
                "idempotency_key": idem,
                "previewable": previewable,
                "preview_affected_rows": affected,
                "preview_digest": digest,
                "propose_request_id": request,
                "zens_request_id": zens,
                "expires_at": self.now + timedelta(minutes=30),
                "status": "pending_confirmation",
                "affected_rows": None,
                "error_code": "",
                "started_at": None,
                "confirmed_by": None,
                "execute_request_id": None,
            }
            self.runs[run] = row
            return row.copy()
        if "UPDATE df.action_runs SET status='running'" in sql:
            row = self.runs[args[0]]
            row.update(
                status="running",
                confirmed_by=args[1],
                execute_request_id=args[2],
                external_ref=args[3],
            )
            return row.copy()
        if "UPDATE df.action_runs SET status=$2" in sql:
            row = self.runs[args[0]]
            if len(args) == 3:
                row.update(status=args[1], error_code=args[2])
                return row.copy()
            if row["status"] != args[5]:
                return None
            row.update(
                status=args[1], error_code=args[2], affected_rows=args[3], http_status=args[4]
            )
            return row.copy()
        raise AssertionError(sql)

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, args))
        if "FROM df.key_epoch_state" in sql:
            return self.epoch_rows
        if "FROM df.action_runs" in sql:
            return [
                r.copy()
                for r in self.runs.values()
                if r["action_id"] == args[0]
                and r["idempotency_key"] == args[1]
                and r["status"] in ("pending_confirmation", "running", "succeeded")
            ]
        raise AssertionError(sql)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        if sql == "SELECT clock_timestamp()":
            return self.now
        if "INSERT INTO df.sealed_secrets" in sql:
            id = uuid4()
            self.secrets[id] = dict(
                zip(
                    (
                        "tenant",
                        "owner",
                        "version",
                        "kek_id",
                        "wrapped_dek",
                        "dek_nonce",
                        "nonce",
                        "ciphertext",
                    ),
                    args,
                    strict=True,
                )
            )
            return id
        if "INSERT INTO df.df_jobs" in sql:
            return self.job
        if "INSERT INTO df.audit_log" in sql:
            return uuid4()
        if "FROM df.df_jobs" in sql:
            return uuid4() if self.lease else None
        if "UPDATE df.action_runs SET started_at" in sql:
            row = self.runs[args[0]]
            if row["started_at"] is not None:
                return None
            row["started_at"] = self.now
            return row["id"]
        raise AssertionError(sql)


class MemoryDB:
    def __init__(self, tx: MemoryTx) -> None:
        self.tx = tx

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[MemoryTx]:
        assert tenant == TENANT
        yield self.tx


class Backend:
    def __init__(self) -> None:
        self.preview_result = Preview(None)
        self.outcome = Outcome("succeeded", http_status=200)
        self.preview_error: Exception | None = None
        self.execute_error: Exception | None = None
        self.preview_count = 0
        self.execute_count = 0

    async def preview(self, action: Row, params: dict[str, Any], caller: Caller, tx: Tx) -> Preview:
        self.preview_count += 1
        if self.preview_error:
            raise self.preview_error
        return self.preview_result

    async def execute(
        self,
        action: Row,
        params: dict[str, Any],
        expected: int | None,
        idempotency_key: str,
        caller: Caller,
    ) -> Outcome:
        self.execute_count += 1
        if self.execute_error:
            raise self.execute_error
        return self.outcome


@pytest.fixture
def svc(monkeypatch: pytest.MonkeyPatch) -> tuple[Actions, MemoryTx, Backend]:
    tx = MemoryTx()
    backend = Backend()

    async def load(*args: Any) -> Any:
        if not tx.allowed:
            raise PolicyError("fixture")
        return SimpleNamespace(principal=object(), grants=[])

    monkeypatch.setattr(runs, "load_snapshot_tx", load)
    monkeypatch.setattr(runs, "decide_resource", lambda *args: True)
    master = Secret(random_key())
    tx.epoch_rows = legacy_epoch_rows(master)
    return Actions(cast(Database, MemoryDB(tx)), master, backend), tx, backend


def context(tx: MemoryTx, run: UUID | None, kind: str = "action_execute") -> JobContext:
    return JobContext(
        cast(Database, MemoryDB(tx)),
        Job(uuid4(), TENANT, kind, run, {}, 1, 3, "worker"),
        SYSTEM_CLOCK,
    )


@pytest.mark.req("06:C-34")
@pytest.mark.asyncio
async def test_state_success_replay_and_unknown(svc: tuple[Actions, MemoryTx, Backend]) -> None:
    service, tx, backend = svc
    preview = await service.propose(CALLER, ACTION, {"x": "value"})
    assert preview.summary == "Confirm ***"
    assert (await service.propose(CALLER, ACTION, {"x": "value"})).id == preview.id
    assert backend.preview_count == 1
    assert (
        await service.confirm(CALLER, preview.id, confirm_irreversible=True)
    ).status == "running"
    with pytest.raises(ActionFailure, match="action_running"):
        await service.propose(CALLER, ACTION, {"x": "value"})
    assert (await service.execute_job(context(tx, preview.id))) == {"status": "succeeded"}
    assert await service.execute_job(context(tx, preview.id)) == {"status": "succeeded"}
    assert backend.execute_count == 1
    with pytest.raises(ActionFailure, match="action_duplicate"):
        await service.propose(CALLER, ACTION, {"x": "value"})
    second = await service.propose(CALLER, ACTION, {"x": "second"})
    await service.confirm(CALLER, second.id, confirm_irreversible=True)
    tx.runs[second.id]["started_at"] = NOW
    assert await service.execute_job(context(tx, second.id)) == {"status": "unknown"}
    assert backend.execute_count == 1
    third = await service.propose(CALLER, ACTION, {"x": "third"})
    await service.confirm(CALLER, third.id, confirm_irreversible=True)
    backend.execute_error = TimeoutError()
    assert await service.execute_job(context(tx, third.id)) == {"status": "unknown"}
    assert backend.execute_count == 2


@pytest.mark.req("06:C-34")
@pytest.mark.asyncio
async def test_propose_validation_expiry_cancel_and_confirm_changes(
    svc: tuple[Actions, MemoryTx, Backend],
) -> None:
    service, tx, backend = svc
    tx.allowed = False
    with pytest.raises(ActionFailure, match="action_not_found"):
        await service.propose(CALLER, ACTION, {"x": "value"})
    tx.allowed = True
    assert tx.action
    tx.action["enabled"] = False
    with pytest.raises(ActionFailure, match="action_disabled"):
        await service.propose(CALLER, ACTION, {"x": "value"})
    tx.action["enabled"] = True
    backend.preview_error = TimeoutError()
    with pytest.raises(ActionFailure, match="action_execution_failed"):
        await service.propose(CALLER, ACTION, {"x": "value"})
    backend.preview_error = None
    backend.preview_result = Preview(1)
    with pytest.raises(ActionFailure, match="action_execution_failed"):
        await service.propose(CALLER, ACTION, {"x": "value"})
    tx.action["target"] = '{"kind":"sql"}'
    tx.action["max_affected_rows"] = 2
    for n, code in ((0, "action_no_rows_matched"), (3, "action_too_many_rows")):
        backend.preview_result = Preview(n)
        with pytest.raises(ActionFailure, match=code):
            await service.propose(CALLER, ACTION, {"x": "value"})
    backend.preview_result = Preview(1, ({"row": 1},))
    first = await service.propose(CALLER, ACTION, {"x": "value"})
    tx.now = NOW + timedelta(minutes=31)
    next_run = await service.propose(CALLER, ACTION, {"x": "value"})
    assert next_run.id != first.id and tx.runs[first.id]["status"] == "expired"
    assert (await service.cancel(CALLER, next_run.id)).status == "canceled"
    trial = Caller(TENANT, USER, "agent", uuid4(), uuid4(), True)
    t = await service.propose(trial, ACTION, {"x": "trial"})
    assert (await service.confirm(trial, t.id)).status == "canceled"
    changed = await service.propose(CALLER, ACTION, {"x": "changed"})
    tx.action["version"] = 2
    assert (
        await service.confirm(CALLER, changed.id, confirm_irreversible=True)
    ).code == "action_changed"
    source = await service.propose(CALLER, ACTION, {"x": "source"})
    tx.action["source_config_version"] = 2
    assert (
        await service.confirm(CALLER, source.id, confirm_irreversible=True)
    ).code == "action_changed"
    rejected = await service.propose(CALLER, ACTION, {"x": "rejected"})
    tx.allowed = False
    assert (
        await service.confirm(CALLER, rejected.id, confirm_irreversible=True)
    ).status == "rejected"
    tx.allowed = True
    expired = await service.propose(CALLER, ACTION, {"x": "expired"})
    tx.now += timedelta(minutes=31)
    assert await service.expire_job(context(tx, expired.id, "action_expire")) == {"expired": 1}
    assert await service.expire_job(context(tx, expired.id, "action_expire")) == {"expired": 0}
    with pytest.raises(JobFailed):
        await service.expire_job(context(tx, None))
    with pytest.raises(ActionFailure):
        await service.confirm(CALLER, uuid4(), confirm_irreversible=True)


@pytest.mark.security
@pytest.mark.req("06:C-34")
@pytest.mark.asyncio
async def test_execution_checks_and_lease(svc: tuple[Actions, MemoryTx, Backend]) -> None:
    service, tx, backend = svc
    assert tx.action
    run = await service.propose(CALLER, ACTION, {"x": "v"})
    await service.confirm(CALLER, run.id, confirm_irreversible=True)
    tx.lease = False
    with pytest.raises(LeaseLost):
        await service.execute_job(context(tx, run.id))
    tx.lease = True
    tx.action["source_config_version"] = 2
    assert await service.execute_job(context(tx, run.id)) == {"status": "failed"}
    assert backend.execute_count == 0
    other = await service.propose(CALLER, ACTION, {"x": "w"})
    await service.confirm(CALLER, other.id, confirm_irreversible=True)
    tx.allowed = False
    assert await service.execute_job(context(tx, other.id)) == {"status": "failed"}
    tx.allowed = True
    third = await service.propose(CALLER, ACTION, {"x": "z"})
    await service.confirm(CALLER, third.id, confirm_irreversible=True)
    tx.action["version"] = 2
    assert await service.execute_job(context(tx, third.id)) == {"status": "failed"}
    with pytest.raises(JobFailed):
        await service.execute_job(context(tx, None))
    registry = Registry()
    service.register(registry)
    assert registry.claimable(embedded=True) == ["action_execute", "action_expire"]


@pytest.mark.req("11:11-23")
@pytest.mark.asyncio
async def test_callback_caller_and_cancel_installation_recording(
    svc: tuple[Actions, MemoryTx, Backend],
) -> None:
    service, tx, _ = svc
    web = await service.propose(CALLER, ACTION, {"x": "web"})
    with pytest.raises(ActionFailure):
        await service.callback_caller(TENANT, USER, uuid4(), web.id)
    with pytest.raises(ActionFailure):
        await service.cancel_installation(TENANT, uuid4(), uuid4(), web.id, "cancelled")
    caller = Caller(TENANT, USER, "agent", uuid4(), uuid4())
    agent = await service.propose(caller, ACTION, {"x": "agent"})
    verified = await service.callback_caller(TENANT, USER, uuid4(), agent.id)
    assert verified.turn == caller.turn
    assert (await service.status(TENANT, agent.id)).status == "pending_confirmation"
    assert (
        await service.cancel_installation(TENANT, uuid4(), uuid4(), agent.id, "expired")
    ).status == "canceled"
    assert (
        await service.cancel_installation(TENANT, uuid4(), uuid4(), agent.id, "cancelled")
    ).status == "canceled"
    with pytest.raises(ActionFailure):
        await service.cancel_installation(TENANT, uuid4(), uuid4(), agent.id, "bad")
    with pytest.raises(ActionFailure):
        await service.status(TENANT, uuid4())


@pytest.mark.asyncio
async def test_production_target_recheck_on_reuse_confirm_and_worker(
    svc: tuple[Actions, MemoryTx, Backend], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, tx, backend = svc
    stale = False
    calls: list[str] = []

    async def validate_target(*args: Any) -> None:
        calls.append("checked")
        if stale:
            raise ActionFailure("action_changed")

    monkeypatch.setattr(backend, "validate_target", validate_target, raising=False)
    first = await service.propose(CALLER, ACTION, {"x": "first"})
    assert (await service.propose(CALLER, ACTION, {"x": "first"})).reused
    stale = True
    with pytest.raises(ActionFailure, match="action_changed"):
        await service.propose(CALLER, ACTION, {"x": "first"})
    rejected = await service.confirm(CALLER, first.id, confirm_irreversible=True)
    assert rejected.status == "failed" and rejected.code == "action_changed"
    stale = False
    second = await service.propose(CALLER, ACTION, {"x": "second"})
    assert (await service.confirm(CALLER, second.id, confirm_irreversible=True)).status == "running"
    stale = True
    assert await service.execute_job(context(tx, second.id)) == {"status": "failed"}
    assert not backend.execute_count and len(calls) >= 5


@pytest.mark.security
@pytest.mark.asyncio
async def test_action_params_actual_epoch_envelope_and_standby_refused(
    svc: tuple[Actions, MemoryTx, Backend],
) -> None:
    old, tx, backend = svc
    candidate = Secret(random_key())
    standby = Actions(old.db, candidate, backend, previous=old.master)
    pending = await old.propose(CALLER, ACTION, {"x": "legacy"})
    original = tx.secrets[tx.runs[pending.id]["params_secret_id"]]
    assert original["kek_id"] == 1
    canaries = (_canary(old.master, 1), _canary(candidate, 2))
    tx.epoch_rows = [dict(_row("prepared", 1, 2, 3, value)) for value in canaries]
    with pytest.raises(ActionFailure, match="action_execution_failed"):
        await standby.propose(CALLER, ACTION, {"x": "standby"})
    with pytest.raises(ActionFailure, match="action_execution_failed"):
        await standby.confirm(CALLER, pending.id, confirm_irreversible=True)
    assert backend.preview_count == 1 and backend.execute_count == 0
    await old.confirm(CALLER, pending.id, confirm_irreversible=True)
    tx.epoch_rows = [dict(_row("rewrapping", 2, 1, 4, value)) for value in canaries]
    with pytest.raises(ActionFailure, match="action_execution_failed"):
        await old.execute_job(context(tx, pending.id))
    assert tx.runs[pending.id]["started_at"] is None and backend.execute_count == 0
    assert await standby.execute_job(context(tx, pending.id)) == {"status": "succeeded"}
    assert backend.execute_count == 1
    fresh = await standby.propose(CALLER, ACTION, {"x": "next"})
    assert tx.secrets[tx.runs[fresh.id]["params_secret_id"]]["kek_id"] == 2
