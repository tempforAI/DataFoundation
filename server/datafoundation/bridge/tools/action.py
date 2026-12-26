"""P113's real proposal-only service, never confirm or execute from MCP."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from datafoundation.actions.params import ActionFailure
from datafoundation.actions.runs import Actions
from datafoundation.actions.runs import Caller as ActionCaller
from datafoundation.bridge.tools.result import ERRORS, Output, ToolError
from datafoundation.bridge.tools.service import Caller
from datafoundation.policy.decision import PolicyError, decide_resource
from datafoundation.policy.repository import load_snapshot_tx


class ActionPreview:
    def __init__(self, actions: Actions) -> None:
        self.actions = actions

    async def __call__(self, caller: Caller, args: Mapping[str, Any]) -> Output:
        async with self.actions.db.in_tenant(caller.tenant) as tx:
            try:
                snap = await load_snapshot_tx(tx, caller.tenant, caller.user, "agent")
            except PolicyError:
                raise ToolError("unauthorized") from None
            now = await tx.fetchval("SELECT clock_timestamp()")
            rows = await tx.fetch(
                """SELECT a.id,a.key,a.name,a.irreversible,a.version FROM df.actions a
                   JOIN df.sources s ON s.id=a.source_id AND s.tenant_id=a.tenant_id
                   WHERE a.enabled AND a.agent_enabled AND s.allow_actions
                   AND (a.key=$1 OR a.name=$1)""",
                args["action"],
            )
            matches = [
                row
                for row in rows
                if decide_resource(
                    snap.principal, "action", str(row["id"]), "write", snap.grants, now
                )
            ]
        if len(matches) != 1:
            raise ToolError("action_not_found")
        chosen = matches[0]
        try:
            run = await self.actions.propose(
                ActionCaller(
                    caller.tenant,
                    caller.user,
                    "agent",
                    caller.request,
                    caller.turn,
                    caller.trial,
                    caller.agent,
                    caller.zens_id,
                ),
                chosen["id"],
                dict(args["params"]),
            )
        except ActionFailure as exc:
            code = (
                "action_not_found"
                if exc.code == "permission_denied"
                else (exc.code if exc.code in ERRORS else "action_disabled")
            )
            raise ToolError(code) from None
        if run.status != "pending_confirmation":
            raise ToolError("action_disabled")
        async with self.actions.db.in_tenant(caller.tenant) as tx:
            try:
                current_snapshot = await load_snapshot_tx(tx, caller.tenant, caller.user, "agent")
                now = await tx.fetchval("SELECT clock_timestamp()")
                if not decide_resource(
                    current_snapshot.principal,
                    "action",
                    str(chosen["id"]),
                    "write",
                    current_snapshot.grants,
                    now,
                ):
                    raise ToolError("action_not_found")
            except PolicyError:
                raise ToolError("unauthorized") from None
            current = await tx.fetchrow(
                "SELECT version,irreversible FROM df.actions WHERE id=$1 "
                "AND enabled AND agent_enabled",
                chosen["id"],
            )
            if current is None or current["version"] != chosen["version"]:
                raise ToolError("action_disabled")
        # Omit preview row values until the registered target's column-policy
        # proof is explicit; summary was rendered by P113 using masked params.
        return Output(
            "已生成待确认的动作预览，尚未执行。",
            preview={
                "ref": str(run.id),
                "summary": run.summary[:200] or "待确认的动作预览",
                "affected_rows": run.affected,
                "columns": [],
                "rows": [],
                "irreversible": current["irreversible"],
                "expires_at": run.expires_at.isoformat(),
            },
        )
