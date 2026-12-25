"""Manual discovery admission and terminal-job reconciliation fault cases."""

from __future__ import annotations

from typing import Any, cast
from uuid import UUID

import pytest

from datafoundation.connect import discovery_enqueue as module
from datafoundation.connect.discovery_enqueue import DiscoveryInProgress, DiscoveryTicket
from datafoundation.connect.repository import SourceConflict
from datafoundation.store import Tx

TENANT, SOURCE, USER, OLD, JOB, BATCH, NEW_JOB = (UUID(int=i) for i in range(1, 8))


class Memory:
    def __init__(self) -> None:
        self.running: dict[str, Any] | None = None
        self.orphan: UUID | None = None
        self.seq = 2
        self.batch: UUID | None = BATCH
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        assert "FOR UPDATE OF d" in sql and args == (TENANT, SOURCE)
        return self.running

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        if "FROM df.df_jobs" in sql:
            return self.orphan
        if "max(seq)" in sql:
            return self.seq
        if "INSERT INTO df.source_discoveries" in sql:
            assert args == (TENANT, SOURCE, self.seq, 3)
            return self.batch
        raise AssertionError(sql)

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((sql, args))
        assert args[0] == TENANT
        return "OK"


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-07")
async def test_pending_duplicate_and_orphan_reject_without_insert() -> None:
    mem = Memory()
    mem.running = {"id": OLD, "job_id": JOB, "job_status": "pending"}
    with pytest.raises(DiscoveryInProgress) as exc:
        await module.schedule_discovery(cast(Tx, mem), TENANT, SOURCE, 3, USER)
    assert exc.value.job_id == JOB and len(mem.calls) == 1
    mem.running = None
    mem.orphan = JOB
    with pytest.raises(DiscoveryInProgress) as exc:
        await module.schedule_discovery(cast(Tx, mem), TENANT, SOURCE, 3, USER)
    assert exc.value.job_id == JOB and not any("INSERT" in sql for sql, _ in mem.calls)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-07")
async def test_terminal_reconciliation_and_new_job(monkeypatch: pytest.MonkeyPatch) -> None:
    mem = Memory()
    mem.running = {"id": OLD, "job_id": JOB, "job_status": "canceled"}

    async def enqueue(tx: Tx, **kwargs: Any) -> UUID:
        assert cast(object, tx) is mem
        assert kwargs["tenant_id"] == TENANT and kwargs["requested_by"] == USER
        assert kwargs["target_id"] == SOURCE and kwargs["priority"] == 10
        assert kwargs["payload"] == {"discovery_id": str(BATCH), "config_version": 3}
        return NEW_JOB

    monkeypatch.setattr(module, "enqueue", enqueue)
    assert await module.schedule_discovery(
        cast(Tx, mem), TENANT, SOURCE, 3, USER
    ) == DiscoveryTicket(NEW_JOB, BATCH)
    assert any("error_code='discovery_job_incomplete'" in sql for sql, _ in mem.calls)
    assert any("SET job_id" in sql and args == (TENANT, BATCH, NEW_JOB) for sql, args in mem.calls)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-07")
async def test_bounds_and_enqueue_failure_no_false_ticket(monkeypatch: pytest.MonkeyPatch) -> None:
    mem = Memory()
    mem.seq = 2_147_483_648
    with pytest.raises(SourceConflict, match="source_state_invalid"):
        await module.schedule_discovery(cast(Tx, mem), TENANT, SOURCE, 3, USER)
    mem.seq = 2
    mem.batch = None
    with pytest.raises(SourceConflict, match="source_state_invalid"):
        await module.schedule_discovery(cast(Tx, mem), TENANT, SOURCE, 3, USER)
    mem.batch = BATCH

    async def duplicate(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(module, "enqueue", duplicate)
    with pytest.raises(DiscoveryInProgress) as exc:
        await module.schedule_discovery(cast(Tx, mem), TENANT, SOURCE, 3, USER)
    assert exc.value.job_id is None
    assert not any("SET job_id" in sql for sql, _ in mem.calls)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-07")
async def test_discovery_route_error_details_and_server_request_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import FastAPI, Request

    from datafoundation.api.errors import ApiError
    from datafoundation.config import Role, load_settings
    from datafoundation.connect.discovery_routes import discover_source
    from datafoundation.connect.service import SourceService
    from tests.connect.test_service_unit import PRINCIPAL
    from tests.support.env import base_env

    app = FastAPI()
    app.state.settings = load_settings(base_env(), Role.SERVER)
    app.state.db = object()
    scope = {
        "type": "http",
        "app": app,
        "state": {"principal": PRINCIPAL, "request_id": str(JOB)},
    }
    request = Request(scope)
    state: dict[str, object] = {"value": DiscoveryTicket(NEW_JOB, BATCH)}

    async def discover(
        self: SourceService, principal: object, source: UUID, *, request_id: UUID | None
    ) -> DiscoveryTicket:
        assert principal is PRINCIPAL and source == SOURCE and request_id == JOB
        value = state["value"]
        if isinstance(value, Exception):
            raise value
        assert isinstance(value, DiscoveryTicket)
        return value

    monkeypatch.setattr(SourceService, "discover", discover)
    result = await discover_source(request, SOURCE)
    assert result.job_id == NEW_JOB and result.discovery_id == BATCH
    for exc, code, details in (
        (DiscoveryInProgress(JOB), "discovery_in_progress", {"job_id": str(JOB)}),
        (DiscoveryInProgress(None), "discovery_in_progress", None),
        (SourceConflict("source_not_verified"), "source_not_verified", None),
        (SourceConflict("private internal"), "permission_denied", None),
    ):
        state["value"] = exc
        with pytest.raises(ApiError, match=code) as error:
            await discover_source(request, SOURCE)
        assert error.value.details == details
