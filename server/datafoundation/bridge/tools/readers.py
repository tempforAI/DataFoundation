"""Thin adapters for the signed-agent gateway, never construct a web session."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from datafoundation.bridge.tools.catalog import Catalog
from datafoundation.bridge.tools.result import ERRORS, Output, ToolError
from datafoundation.bridge.tools.service import Caller
from datafoundation.gateway.agent import AgentCaller
from datafoundation.gateway.api_fetch import ApiFetch
from datafoundation.gateway.service import QueryLimits, QueryService
from datafoundation.gateway.syntax import GatewayError
from datafoundation.policy.explain import VisibilityProvider


def _caller(caller: Caller, tool: str) -> AgentCaller:
    if caller.client_id is None or caller.name != tool:
        raise ToolError("unauthorized")
    return AgentCaller(
        caller.tenant,
        caller.user,
        caller.installation,
        caller.client_id,
        caller.turn,
        caller.request,
        caller.name,
        caller.scope,
        caller.exp,
        caller.zens_id,
        caller.agent,
        caller.version,
        caller.trial,
    )


def _error(exc: GatewayError) -> ToolError:
    if exc.code in ERRORS or exc.code in {
        "engine_unavailable",
        "audit_unavailable",
        "internal_error",
    }:
        return ToolError(exc.code)
    return ToolError("internal_error")


class SqlQuery:
    def __init__(self, service: QueryService, visibility: VisibilityProvider | None = None) -> None:
        self.service, self.visibility = service, visibility

    async def __call__(self, caller: Caller, args: Mapping[str, Any]) -> Output:
        try:
            result = await self.service.execute_agent(
                _caller(caller, "sql_query"),
                args["sql"],
                limits=QueryLimits(max_rows=args.get("max_rows", 100), timeout_seconds=10),
                visibility=self.visibility,
            )
        except GatewayError as exc:
            raise _error(exc) from None
        permission_text = "权限说明未返回。"
        if isinstance(result.applied, Mapping):
            filtered = result.applied.get("filtered")
            summary = result.applied.get("summary")
            if filtered is True and isinstance(summary, str) and summary == "已按权限过滤数据":
                permission_text = summary
            elif filtered is False and isinstance(summary, str) and summary == "":
                permission_text = "已按你的权限计算:涉及的数据没有行过滤或脱敏。"
        text = f"查询目的：{args['purpose']}。\n{permission_text}\n"
        if result.truncated:
            text += "网关结果已截断；此处行数不是完整结果总数。"
        if result.source_changed:
            text += "注意：此前结果的来源数据在此期间已更新，结果可能与之前不同。"
        if result.result_code:
            text += f"本回合可通过 result.{result.result_code} 复用该逻辑查询。"
        else:
            text += "本次无可复用编号。"
        return Output(
            text,
            result.dataset_ids,
            tuple(c["name"] for c in result.columns),
            result.rows,
            result.row_count,
            truncated=result.truncated,
            truncated_by=result.truncated_by,
            result_code=result.result_code,
        )


class ApiReader:
    def __init__(self, service: ApiFetch, catalog: Catalog) -> None:
        self.service, self.catalog = service, catalog

    async def __call__(self, caller: Caller, args: Mapping[str, Any]) -> Output:
        agent = _caller(caller, "api_fetch")
        found = await self.catalog.call(
            caller.tenant, caller.user, "dataset_describe", {"dataset": args["dataset"]}
        )
        if len(found.datasets) != 1:
            return replace(found, clarification=True)
        dataset = found.datasets[0]
        try:
            result = await self.service.fetch(
                agent, dataset, dict(args.get("params", {})), max_rows=args.get("max_rows", 50)
            )
        except GatewayError as exc:
            raise _error(exc) from None
        text = f"接口：{result.label}。结果已按当前数据权限过滤。"
        if result.truncated:
            text += "接口返回已截断；此处行数不是完整结果总数。"
        return Output(text, (dataset,), result.columns, result.rows, result.row_count)
