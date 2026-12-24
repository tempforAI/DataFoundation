from __future__ import annotations

from dataclasses import replace
from typing import Any, cast
from uuid import UUID

import pytest
from fastapi import FastAPI, Request, Response

from datafoundation.actions import routes
from datafoundation.actions.params import ActionFailure
from datafoundation.actions.runs import Run
from datafoundation.api.errors import ApiError
from datafoundation.connect.repository import SourceConflict
from tests.actions.test_definitions_unit import ACTION, DB, DEF, NOW, PRINCIPAL, SOURCE, USER, Tx

RUN = UUID(int=20)
PREVIEW = Run(RUN, "pending_confirmation", "", False, None, NOW)


class Services:
    def __init__(self) -> None:
        self.fail = ""
        self.run = PREVIEW
        self.trial = False
        self.view: dict[str, Any] = {"id": RUN, "version": 1, "status": "pending_confirmation"}

    def check(self) -> None:
        if self.fail:
            raise ActionFailure(self.fail)

    async def list(self, *args: Any, **kwargs: Any) -> tuple[list[Any], int]:
        self.check()
        return [self.view], 1

    async def create(self, *args: Any) -> UUID:
        self.check()
        return ACTION

    async def get(self, *args: Any) -> dict[str, Any]:
        self.check()
        return self.view

    async def update(self, *args: Any, **kwargs: Any) -> None:
        self.check()

    async def delete(self, *args: Any) -> None:
        self.check()

    async def propose(self, caller: Any, *args: Any) -> Run:
        if self.trial and not caller.trial:
            raise ActionFailure("action_disabled")
        self.check()
        return self.run

    async def confirm(self, *args: Any, **kwargs: Any) -> Run:
        self.check()
        return self.run

    async def status(self, *args: Any, **kwargs: Any) -> Run:
        self.check()
        return replace(self.run, status="succeeded")

    async def cancel(self, *args: Any, **kwargs: Any) -> Run:
        self.check()
        return replace(self.run, status="canceled")


@pytest.fixture
def fixture(monkeypatch: pytest.MonkeyPatch) -> tuple[Request, Services]:
    service = Services()
    app = FastAPI()
    app.state.db = object()
    request = Request(
        {"type": "http", "app": app, "state": {"request_id": str(RUN), "principal": PRINCIPAL}}
    )
    monkeypatch.setattr(routes, "_services", lambda *args: (PRINCIPAL, service, service))
    monkeypatch.setattr(routes, "current_principal", lambda *args: PRINCIPAL)

    async def read(*args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], int]:
        service.check()
        return [service.view], 1

    monkeypatch.setattr(routes, "_read_runs", read)
    return request, service


def make_body() -> routes.Body:
    return routes.Body(**DEF.__dict__)


@pytest.mark.asyncio
async def test_route_handlers_success_and_failure(fixture: tuple[Request, Services]) -> None:
    request, svc = fixture
    body = make_body()
    update = routes.Update(**body.model_dump(), enabled=False)
    preview = routes.PreviewBody(params={"x": "y"})
    execute = routes.ExecuteBody(confirm_irreversible=True)
    assert (await routes.list_actions(request))["total"] == 1
    assert (await routes.create_action(request, body))["id"] == RUN
    assert (await routes.get_action(request, ACTION))["id"] == RUN
    assert (await routes.update_action(request, ACTION, update))["version"] == 1
    assert (await routes.delete_action(request, ACTION)).status_code == 204
    response = Response(status_code=201)
    assert (await routes.preview_action(request, response, ACTION, preview))["action_run_id"] == RUN
    svc.trial = True
    svc.run = replace(PREVIEW, reused=True)
    await routes.preview_action(request, response, ACTION, preview)
    assert response.status_code == 200
    svc.run = replace(PREVIEW, status="running")
    assert (await routes.execute_action(request, RUN, execute))["id"] == RUN
    assert (await routes.cancel_action(request, RUN))["id"] == RUN
    assert (await routes.get_run(request, RUN))["id"] == RUN
    assert (await routes.list_runs(request))["total"] == 1
    svc.view["status"] = "running"
    with pytest.raises(ApiError, match="preview_closed"):
        await routes.cancel_action(request, RUN)
    svc.run = replace(PREVIEW, status="unknown")
    with pytest.raises(ApiError, match="action_outcome_unknown"):
        await routes.execute_action(request, RUN, execute)
    svc.fail = "permission_denied"
    for awaitable in (
        routes.list_actions(request),
        routes.create_action(request, body),
        routes.get_action(request, ACTION),
        routes.update_action(request, ACTION, update),
        routes.delete_action(request, ACTION),
        routes.preview_action(request, response, ACTION, preview),
        routes.execute_action(request, RUN, execute),
        routes.cancel_action(request, RUN),
        routes.get_run(request, RUN),
        routes.list_runs(request),
    ):
        with pytest.raises(ApiError, match="permission_denied"):
            await awaitable


def test_registered_contract_schema_and_validation() -> None:
    app = FastAPI()
    app.include_router(routes.router)
    schema = app.openapi()
    assert len(schema["paths"]) == 7
    assert "ActionOut" in schema["components"]["schemas"]
    assert "RunOut" in schema["components"]["schemas"]
    assert "params_secret_id" not in schema["components"]["schemas"]["RunOut"]["properties"]
    with pytest.raises(ActionFailure):
        routes.Body(**DEF.__dict__, owner_id=SOURCE).definition(PRINCIPAL)
    assert routes._error(SourceConflict("bogus")).code == "validation_failed"
    for status in ("rejected", "expired", "failed", "unknown", "canceled"):
        with pytest.raises(ActionFailure):
            routes._run_error(replace(PREVIEW, status=status))


class ReadTx(Tx):
    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "count(*)" in sql:
            return 1
        return True

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        assert args[1] == USER
        return [
            {
                "id": RUN,
                "action_id": ACTION,
                "action_key": "send",
                "action_name": "Send",
                "action_version": 1,
                "requested_by": USER,
                "requested_name": "Owner",
                "confirmed_by": USER,
                "confirmed_name": "Owner",
                "params_masked": '{"x":"***"}',
                "error_code": "action_execution_failed",
                "error_message": "",
                "channel": "web",
                "external_ref": None,
                "turn_id": None,
                "trial": False,
                "status": "failed",
                "previewable": False,
                "preview_affected_rows": None,
                "affected_rows": None,
                "http_status": None,
                "response_excerpt": "",
                "created_at": NOW,
                "expires_at": NOW,
                "started_at": None,
                "finished_at": NOW,
            }
        ]


@pytest.mark.asyncio
async def test_read_projection_and_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    async def active(*args: Any) -> None:
        pass

    monkeypatch.setattr(routes, "_active", active)
    from datafoundation.store import Database

    db = cast(Database, DB(ReadTx()))
    items, total = await routes._read_runs(db, PRINCIPAL, id=RUN)
    assert total == 1 and items[0]["params_masked"] == {"x": "***"}
    assert "params_secret_id" not in items[0]
    with pytest.raises(ActionFailure):
        await routes._read_runs(db, PRINCIPAL, offset=-1)
    with pytest.raises(ActionFailure):
        await routes._read_runs(db, PRINCIPAL, limit=201)
