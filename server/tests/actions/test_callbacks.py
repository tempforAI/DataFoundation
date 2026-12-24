from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from datafoundation.actions.callbacks import ActionCallbacks, _response
from datafoundation.actions.params import ActionFailure
from datafoundation.actions.runs import Actions, Caller, Run
from datafoundation.api.errors import ApiError

TENANT, USER, INSTALL, RUN = (UUID(int=i) for i in range(1, 5))
NOW = datetime(2026, 12, 24, tzinfo=UTC)
CLAIMS = {"tid": str(TENANT), "sub": str(USER), "iid": str(INSTALL)}
CONFIRM = {
    "proposal_id": "p",
    "tool": "action_propose",
    "confirmed_by": {"id": str(USER), "name": "Test"},
    "confirmed_at": NOW.isoformat(),
}


def state(status: str, code: str = "") -> Run:
    return Run(RUN, status, code, False, 1, NOW, completed_at=NOW)


class Memory:
    def __init__(self) -> None:
        self.result = state("running")
        self.next = state("succeeded")
        self.fail: Exception | None = None

    async def callback_caller(self, *args: Any) -> Caller:
        if self.fail:
            raise self.fail
        return Caller(TENANT, USER, "agent", uuid4(), uuid4())

    async def confirm(self, *args: Any, **kwargs: Any) -> Run:
        return self.result

    async def status(self, *args: Any) -> Run:
        return self.next

    async def cancel_installation(self, *args: Any) -> Run:
        if self.fail:
            raise self.fail
        return self.result


@pytest.mark.req("11:11-23")
@pytest.mark.asyncio
async def test_callback_mapping_poll_and_terminal() -> None:
    memory = Memory()
    adapter = ActionCallbacks(cast(Actions, memory), wait_seconds=0.3)
    result = await adapter.handle("action", CLAIMS, str(RUN), CONFIRM, uuid4(), "", "p")
    assert result["status"] == "succeeded"
    memory.next = state("running")
    result = await adapter.handle("action", CLAIMS, str(RUN), CONFIRM, uuid4(), "", "p")
    assert result["status"] == "running" and result["completed_at"] is None
    for status, expected in (
        ("canceled", "cancelled"),
        ("expired", "already_closed"),
        ("rejected", "already_closed"),
        ("running", "already_executed"),
        ("succeeded", "already_executed"),
    ):
        memory.result = state(status)
        assert (
            await adapter.handle(
                "cancel",
                CLAIMS,
                str(RUN),
                {"proposal_id": "p", "reason": "cancelled"},
                uuid4(),
                "",
                "p",
            )
        )["status"] == expected
    assert _response(state("unknown", "action_outcome_unknown"))["status"] == "failed"
    with pytest.raises(ApiError, match="preview_closed"):
        _response(state("expired"))


@pytest.mark.security
@pytest.mark.req("11:11-22")
@pytest.mark.asyncio
async def test_callback_bad_claims_body_and_state_errors() -> None:
    memory = Memory()
    adapter = ActionCallbacks(cast(Actions, memory), wait_seconds=0)
    for purpose, claims, ref, body, key, expected in (
        ("action", {}, str(RUN), CONFIRM, "p", "preview_not_found"),
        ("action", CLAIMS, "bad", CONFIRM, "p", "preview_not_found"),
        ("action", CLAIMS, str(RUN), CONFIRM, "different", "bad_request"),
        ("action", CLAIMS, str(RUN), {**CONFIRM, "params": {}}, "p", "bad_request"),
        (
            "action",
            CLAIMS,
            str(RUN),
            {**CONFIRM, "confirmed_by": {"id": "wrong", "name": "X"}},
            "p",
            "unauthorized",
        ),
        ("action", CLAIMS, str(RUN), {**CONFIRM, "confirmed_at": "bad"}, "p", "bad_request"),
        ("cancel", CLAIMS, str(RUN), {"proposal_id": "p", "reason": "bad"}, "p", "bad_request"),
        ("other", CLAIMS, str(RUN), CONFIRM, "p", "bad_request"),
    ):
        with pytest.raises(ApiError, match=expected):
            await adapter.handle(purpose, claims, ref, body, uuid4(), "", key)
    for failure, expected in (
        (ActionFailure("action_run_not_found"), "preview_not_found"),
        (ActionFailure("preview_closed"), "preview_closed"),
        (ActionFailure("other"), "internal_error"),
    ):
        memory.fail = failure
        with pytest.raises(ApiError, match=expected):
            await adapter.handle("action", CLAIMS, str(RUN), CONFIRM, uuid4(), "", "p")
    memory.fail = ActionFailure("action_running")
    assert (await adapter.handle("action", CLAIMS, str(RUN), CONFIRM, uuid4(), "", "p"))[
        "status"
    ] == "running"
    with pytest.raises(ValueError):
        ActionCallbacks(cast(Actions, memory), wait_seconds=10)
