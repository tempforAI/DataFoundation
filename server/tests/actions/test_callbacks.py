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
CONFIRM: dict[str, Any] = {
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


@pytest.mark.security
@pytest.mark.req("11:11-22")
@pytest.mark.asyncio
async def test_callback_future_fields_are_ignored_without_rebinding_action() -> None:
    class Observed(Memory):
        def __init__(self) -> None:
            super().__init__()
            self.confirmed: list[tuple[Caller, UUID, str]] = []
            self.cancelled: list[tuple[UUID, UUID, UUID, str]] = []

        async def confirm(self, *args: Any, **kwargs: Any) -> Run:
            self.confirmed.append((args[0], args[1], kwargs["external_ref"]))
            return self.result

        async def cancel_installation(self, *args: Any) -> Run:
            self.cancelled.append((args[0], args[1], args[3], args[4]))
            return self.result

    memory = Observed()
    memory.result = state("succeeded")
    adapter = ActionCallbacks(cast(Actions, memory), wait_seconds=0)
    extra = {
        **CONFIRM,
        "future_optional": {"note": ["ignored", {"feature": True}]},
        "confirmed_by": {**CONFIRM["confirmed_by"], "display_hint": "ignored"},
    }
    assert (await adapter.handle("action", CLAIMS, str(RUN), extra, uuid4(), "", "p"))[
        "status"
    ] == "succeeded"
    assert len(memory.confirmed) == 1
    caller, run, external_ref = memory.confirmed[0]
    assert (caller.tenant, caller.user, run, external_ref) == (TENANT, USER, RUN, "p")

    # Explicit parameter/identity/target rebinding is not forward-compatible metadata.
    for key in (
        "params",
        "Params",
        "arguments",
        "target",
        "scope",
        "scopes",
        "tenant_id",
        "installation_id",
        "client_id",
        "user_id",
        "ref",
        "idempotency_key",
    ):
        with pytest.raises(ApiError, match="bad_request"):
            await adapter.handle("action", CLAIMS, str(RUN), {**CONFIRM, key: {}}, uuid4(), "", "p")
    for member in (
        {"id": "wrong", "name": "X", "display_hint": "ignored"},
        {"id": str(USER), "name": "X", "user_id": str(TENANT)},
        {"id": str(USER), "name": "X", "scope": "rebound"},
        {"id": str(USER)},
    ):
        with pytest.raises(ApiError, match="unauthorized"):
            await adapter.handle(
                "action", CLAIMS, str(RUN), {**CONFIRM, "confirmed_by": member}, uuid4(), "", "p"
            )
    for invalid in ({**CONFIRM, "tool": "bad"}, {**CONFIRM, "confirmed_at": 1}):
        with pytest.raises(ApiError, match="bad_request"):
            await adapter.handle("action", CLAIMS, str(RUN), invalid, uuid4(), "", "p")
    assert len(memory.confirmed) == 1

    memory.result = state("canceled")
    cancel = {"proposal_id": "p", "reason": "cancelled", "future_optional": {"note": "ignored"}}
    assert (await adapter.handle("cancel", CLAIMS, str(RUN), cancel, uuid4(), "", "p"))[
        "status"
    ] == "cancelled"
    assert memory.cancelled == [(TENANT, INSTALL, RUN, "cancelled")]
    for forbidden in ("params", "target", "scope", "tenant_id"):
        with pytest.raises(ApiError, match="bad_request"):
            await adapter.handle(
                "cancel", CLAIMS, str(RUN), {**cancel, forbidden: "unused"}, uuid4(), "", "p"
            )
    assert len(memory.cancelled) == 1


@pytest.mark.security
@pytest.mark.req("12:12-22")
@pytest.mark.asyncio
async def test_callback_unknown_subtrees_still_reject_nul_and_excess_depth() -> None:
    memory = Memory()
    adapter = ActionCallbacks(cast(Actions, memory), wait_seconds=0)
    for body, expected_path in (
        (
            {**CONFIRM, "confirmed_by": {**CONFIRM["confirmed_by"], "name": "bad\x00name"}},
            "confirmed_by.name",
        ),
        (
            {**CONFIRM, "future_optional": {"private-key-name": ["bad\x00value"]}},
            "<unknown>.<unknown>[0]",
        ),
        ({**CONFIRM, "contains\x00nul": 1}, "<unknown>"),
    ):
        with pytest.raises(ApiError, match="validation_failed") as error:
            await adapter.handle("action", CLAIMS, str(RUN), body, uuid4(), "", "p")
        details = error.value.details
        assert isinstance(details, list)
        assert any(x["field"] == expected_path for x in details)
        assert "private-key-name" not in str(details) and "bad" not in str(details)
    deep: Any = "leaf"
    for _ in range(63):
        deep = [deep]
    assert (
        await adapter.handle(
            "action", CLAIMS, str(RUN), {**CONFIRM, "future_optional": deep}, uuid4(), "", "p"
        )
    )["status"] in {"running", "succeeded"}
    with pytest.raises(ApiError, match="bad_request"):
        await adapter.handle(
            "action", CLAIMS, str(RUN), {**CONFIRM, "future_optional": [deep]}, uuid4(), "", "p"
        )
