"""Tenant-scoped MCP tool dispatch with explicit capabilities and access audit."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from datafoundation.bridge.tools.catalog import Catalog
from datafoundation.bridge.tools.result import ERRORS, Output, ToolError, error, render
from datafoundation.bridge.tools.schema import DEFINITIONS, definition, validate_args
from datafoundation.clock import SYSTEM_CLOCK, Clock
from datafoundation.policy.explain import VisibilityProvider
from datafoundation.store import Database, StoreError


@dataclass(frozen=True)
class Caller:
    tenant: UUID
    installation: UUID
    user: UUID
    turn: UUID
    request: UUID
    name: str
    zens_id: str = ""
    agent: str = ""
    version: int | None = None
    trial: bool = False
    scope: frozenset[str] = frozenset()
    exp: int = 0
    client_id: UUID | None = None


Handler = Callable[[Caller, Mapping[str, Any]], Awaitable[Output]]


class Tools:
    def __init__(
        self,
        db: Database,
        *,
        clock: Clock = SYSTEM_CLOCK,
        visibility: VisibilityProvider | None = None,
        sql_query: Handler | None = None,
        api_fetch: Handler | None = None,
        action_propose: Handler | None = None,
    ) -> None:
        self.db, self.clock = db, clock
        self.catalog = Catalog(db, clock, visibility)
        self.handlers = {
            k: v
            for k, v in {
                "sql_query": sql_query,
                "api_fetch": api_fetch,
                "action_propose": action_propose,
            }.items()
            if v is not None
        }
        self.rate: dict[tuple[UUID, UUID], tuple[int, int]] = {}
        self.inflight: dict[UUID, int] = {}

    async def scopes(self, tenant: UUID, installation: UUID) -> frozenset[str]:
        async with self.db.in_tenant(tenant) as tx:
            row = await tx.fetchrow(
                """SELECT i.scopes FROM df.zens_installations i
                   JOIN df.tenants t ON t.id=i.tenant_id
                   WHERE i.tenant_id=$1 AND i.installation_id=$2
                   AND i.status='active' AND t.status='active'
                   AND i.synced_at > clock_timestamp()-interval '15 minutes'""",
                tenant,
                installation,
            )
        return frozenset(row["scopes"]) if row else frozenset()

    def names(self, scopes: frozenset[str]) -> tuple[str, ...]:
        if "agent.tools" not in scopes:
            return ()
        return (
            "catalog_search",
            "dataset_describe",
            *(k for k in self.handlers if k != "action_propose" or "agent.actions" in scopes),
        )

    async def list(self, tenant: UUID, installation: UUID) -> list[dict[str, Any]]:
        names = self.names(await self.scopes(tenant, installation))
        items = [definition(name) for name in names]
        if "action_propose" in names:
            for item in items:
                if item["name"] == "catalog_search":
                    item["description"] += "也可查找你有权发现的动作。"
        return items

    def _reserve(self, caller: Caller) -> bool:
        minute = int(self.clock.now().timestamp()) // 60
        key = (caller.tenant, caller.user)
        self.rate = {k: v for k, v in self.rate.items() if v[0] == minute}
        if key not in self.rate and len(self.rate) >= 4096:
            return False
        previous = self.rate.get(key, (minute, 0))[1]
        active = self.inflight.get(caller.tenant, 0)
        if previous >= 30 or active >= 8:
            return False
        self.rate[key] = (minute, previous + 1)
        self.inflight[caller.tenant] = active + 1
        return True

    def _release(self, caller: Caller) -> None:
        n = self.inflight[caller.tenant] - 1
        if n:
            self.inflight[caller.tenant] = n
        else:
            del self.inflight[caller.tenant]

    async def _audit(
        self,
        caller: Caller,
        args: Mapping[str, Any],
        output: Output | None,
        code: str,
        start: float,
        count: int,
    ) -> None:
        # Never persist arbitrary params/secrets or a prompt in tool audit; keys
        # are bounded and values specifically omitted (query gateway owns SQL audit).
        audit_args = json.dumps({"keys": sorted(args), "values_redacted": True}, ensure_ascii=False)
        duration = max(0, int((self.clock.now().timestamp() - start) * 1000))
        async with self.db.in_tenant(caller.tenant) as tx:
            await tx.execute(
                """INSERT INTO df.access_log(tenant_id,request_id,zens_request_id,channel,origin,
                   principal_kind,principal_id,agent_turn_id,agent_tool,agent_key,agent_version,
                   agent_trial,tool_arguments,datasets,rows_returned,duration_ms,status,error_code)
                   VALUES($1,$2,$3,'agent','agent_tool','member',$4,$5,$6,$7,$8,$9,$10::jsonb,
                          $11::jsonb,$12,$13,$14,$15)""",
                caller.tenant,
                caller.request,
                caller.zens_id,
                str(caller.user),
                caller.turn,
                caller.name,
                caller.agent,
                caller.version,
                caller.trial,
                audit_args,
                json.dumps([{"id": str(i)} for i in output.datasets] if output else []),
                count,
                duration,
                "ok"
                if not code
                else "denied"
                if code
                in {
                    "unauthorized",
                    "dataset_not_found",
                    "tenant_suspended",
                    "action_not_found",
                }
                else "error",
                code,
            )

    async def call(self, caller: Caller, raw: Mapping[str, Any]) -> dict[str, Any]:
        start = self.clock.now().timestamp()
        args: dict[str, Any] = {}
        output = None
        code = ""
        result: dict[str, Any]
        reserved = False
        try:
            scopes = await self.scopes(caller.tenant, caller.installation)
            if caller.name not in DEFINITIONS or (
                caller.name not in {"catalog_search", "dataset_describe"}
                and caller.name not in self.handlers
            ):
                code = "bad_request"
                result = {"rpc_error": -32602, "code": code}
                async with asyncio.timeout(1):
                    await self._audit(caller, {}, None, code, start, 0)
                return result
            if caller.name not in self.names(scopes):
                raise ToolError("tenant_suspended")
            try:
                args = validate_args(caller.name, raw)
            except (ValueError, TypeError):
                raise ToolError("bad_request") from None
            reserved = self._reserve(caller)
            if not reserved:
                raise ToolError("too_many_requests")
            async with asyncio.timeout(10):
                if caller.name in ("catalog_search", "dataset_describe"):
                    names = self.names(scopes)
                    output = await self.catalog.call(
                        caller.tenant,
                        caller.user,
                        caller.name,
                        args,
                        actions_enabled="action_propose" in names,
                        api_enabled="api_fetch" in names,
                    )
                else:
                    output = await self.handlers[caller.name](caller, args)
                current_names = self.names(await self.scopes(caller.tenant, caller.installation))
                if caller.name not in current_names or (
                    caller.name in {"catalog_search", "dataset_describe"}
                    and set(self.names(scopes)) != set(current_names)
                ):
                    raise ToolError("tenant_suspended")
                result = render(caller.name, output)
        except ToolError as exc:
            code = exc.code
            result = (
                error(code)
                if code in ERRORS
                else {
                    "rpc_error": -32603,
                    "code": code
                    if code in {"engine_unavailable", "audit_unavailable"}
                    else "internal_error",
                }
            )
            output = None
        except TimeoutError:
            code = "query_timeout"
            result = error(code)
            output = None
        except Exception:
            code = "internal_error"
            result = {"rpc_error": -32603, "code": code}
            output = None
        finally:
            if reserved:
                self._release(caller)
        try:
            count = len(result.get("structuredContent", {}).get("rows", [])) if output else 0
            async with asyncio.timeout(1):
                await self._audit(caller, args, output, code, start, count)
        except (StoreError, TimeoutError):
            return {"rpc_error": -32603, "code": "audit_unavailable"}
        return result
