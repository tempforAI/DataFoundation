from __future__ import annotations

from dataclasses import replace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from datafoundation.bridge.tools.catalog import Catalog
from datafoundation.bridge.tools.readers import ApiReader, SqlQuery
from datafoundation.bridge.tools.result import Output, ToolError, render
from datafoundation.bridge.tools.service import Caller
from datafoundation.gateway.agent import AgentCaller
from datafoundation.gateway.api_fetch import ApiFetch, ApiResult
from datafoundation.gateway.service import QueryResult, QueryService
from datafoundation.gateway.syntax import GatewayError


class FakeSql:
    def __init__(self) -> None:
        self.agent: AgentCaller | None = None
        self.code = "r1"
        self.failure = ""

    async def execute_agent(self, caller: AgentCaller, sql: str, **kwargs: Any) -> QueryResult:
        self.agent = caller
        assert sql == "SELECT 1"
        if self.failure:
            raise GatewayError(self.failure, "never expose raw")
        return QueryResult(
            uuid4(),
            ({"name": "col", "type": "INT"},),
            ((1,),),
            1,
            True,
            "rows",
            1,
            {},
            self.code or None,
            (uuid4(),),
        )


class FakeCatalog:
    def __init__(self, dataset: UUID) -> None:
        self.ids: tuple[UUID, ...] = (dataset,)

    async def call(self, *args: Any) -> Output:
        return Output("candidate", self.ids)


class FakeApi:
    def __init__(self) -> None:
        self.calls = 0
        self.failure = ""

    async def fetch(
        self, caller: AgentCaller, dataset: UUID, params: dict[str, Any], max_rows: int
    ) -> ApiResult:
        self.calls += 1
        assert caller.tool == "api_fetch" and params == {"sku": "x"}
        if self.failure:
            raise GatewayError(self.failure, "never expose raw")
        return ApiResult("fixture", ("id",), ((1,),), True, 1)


@pytest.mark.asyncio
async def test_sql_api_thin_bridge_and_sanitized_errors() -> None:
    caller = Caller(
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        "sql_query",
        scope=frozenset({"openid"}),
        exp=100,
        client_id=uuid4(),
    )
    sql = FakeSql()
    adapter = SqlQuery(cast(QueryService, sql))
    args = {"sql": "SELECT 1", "purpose": "fixture"}
    first = await adapter(caller, args)
    assert "result.r1" in first.text and "不是完整结果总数" in first.text
    assert sql.agent and sql.agent.client_id == caller.client_id and sql.agent.exp == 100
    assert sql.agent.turn_id == caller.turn and sql.agent.scope == caller.scope
    sql.code = ""
    assert "无可复用编号" in (await adapter(caller, args)).text
    with pytest.raises(ToolError, match="unauthorized"):
        await adapter(replace(caller, client_id=None), args)
    for failure, code in [
        ("dataset_not_found", "dataset_not_found"),
        ("engine_unavailable", "engine_unavailable"),
        ("unexpected", "internal_error"),
    ]:
        sql.failure = failure
        with pytest.raises(ToolError, match=code):
            await adapter(caller, args)
    fake = FakeApi()
    catalog = FakeCatalog(uuid4())
    api = ApiReader(cast(ApiFetch, fake), cast(Catalog, catalog))
    c = replace(caller, name="api_fetch")
    a = {"dataset": "fixture", "params": {"sku": "x"}}
    response = render("api_fetch", await api(c, a))
    assert response["structuredContent"]["rows"] == [[1]]
    assert "result.r" not in str(response) and "不是完整结果总数" in str(response)
    catalog.ids = (uuid4(), uuid4())
    assert "structuredContent" not in render("api_fetch", await api(c, a))
    assert fake.calls == 1
    catalog.ids = (uuid4(),)
    fake.failure = "api_params_invalid"
    with pytest.raises(ToolError, match="api_params_invalid"):
        await api(c, a)
