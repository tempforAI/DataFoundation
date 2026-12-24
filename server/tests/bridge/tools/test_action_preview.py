from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from datafoundation.actions.params import ActionFailure
from datafoundation.actions.runs import Actions, Run
from datafoundation.actions.runs import Caller as ActualCaller
from datafoundation.bridge.tools import action as module
from datafoundation.bridge.tools.action import ActionPreview
from datafoundation.bridge.tools.result import ToolError, render
from datafoundation.bridge.tools.service import Caller
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.policy.decision import PolicyError, PolicyPrincipal
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Tx


class Gate:
    def __init__(self) -> None:
        self.caller = Caller(
            uuid4(), uuid4(), uuid4(), uuid4(), uuid4(), "action_propose", trial=True
        )
        self.id = uuid4()
        self.failure = ""
        self.changed = False
        self.revoked = False
        self.calls = 0
        self.db = self
        self.snapshot = Snapshot(
            PolicyPrincipal(
                self.caller.tenant,
                "member",
                "agent",
                user_id=self.caller.user,
                account_role="owner",
            ),
            (),
            (),
        )
        self.run = Run(
            uuid4(),
            "pending_confirmation",
            "",
            False,
            None,
            SYSTEM_CLOCK.now() + timedelta(minutes=30),
            "masked ***",
        )

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Tx]:
        assert tenant == self.caller.tenant
        yield cast(Tx, self)

    async def fetch(self, sql: str, *args: object) -> list[dict[str, Any]]:
        return [{"id": self.id, "version": 1, "irreversible": True}]

    async def fetchrow(self, sql: str, *args: object) -> dict[str, Any]:
        return {"version": 2 if self.changed else 1, "irreversible": True}

    async def fetchval(self, sql: str, *args: object) -> Any:
        return SYSTEM_CLOCK.now()

    async def snap(self, tx: Tx, tenant: UUID, user: UUID, channel: str) -> Snapshot:
        if self.failure == "org":
            raise PolicyError("stale")
        if self.revoked and self.calls:
            return replace(
                self.snapshot, principal=replace(self.snapshot.principal, account_role="member")
            )
        return self.snapshot

    async def propose(self, caller: ActualCaller, action_id: UUID, params: Any) -> Run:
        assert caller.tenant == self.caller.tenant and caller.user == self.caller.user
        assert caller.turn == self.caller.turn and caller.trial and caller.channel == "agent"
        assert action_id == self.id
        self.calls += 1
        if self.failure:
            raise ActionFailure(self.failure)
        return self.run


@pytest.mark.asyncio
async def test_action_preview_recheck_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    g = Gate()
    monkeypatch.setattr(module, "load_snapshot_tx", g.snap)
    service = ActionPreview(cast(Actions, g))
    args = {"action": "ship", "params": {"x": "private"}, "reason": "fixture"}
    result = render("action_propose", await service(g.caller, args))
    assert result["_meta"]["zens/preview"]["summary"] == "masked ***"
    assert "private" not in str(result)
    for failure, code in [
        ("permission_denied", "action_not_found"),
        ("action_params_invalid", "action_params_invalid"),
        ("org", "unauthorized"),
        ("action_changed", "action_disabled"),
    ]:
        g.failure = failure
        with pytest.raises(ToolError, match=code):
            await service(g.caller, args)
    g.failure = ""
    g.changed = True
    with pytest.raises(ToolError, match="action_disabled"):
        await service(g.caller, args)
    g.changed = False
    g.revoked = True
    g.calls = 0
    with pytest.raises(ToolError, match="action_not_found"):
        await service(g.caller, args)
    g.revoked = False
    g.run = replace(g.run, status="failed")
    with pytest.raises(ToolError, match="action_disabled"):
        await service(g.caller, args)
