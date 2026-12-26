from __future__ import annotations

from dataclasses import replace
from typing import Any, cast
from uuid import uuid4

import pytest

from datafoundation.bridge.tools.result import Output, ToolError, error, render
from datafoundation.bridge.tools.schema import DEFINITIONS, definition, validate_args
from datafoundation.bridge.tools.service import Caller, Tools
from datafoundation.store import Database, StoreError


def test_specs_and_argument_validation() -> None:
    assert set(DEFINITIONS) == {
        "catalog_search",
        "dataset_describe",
        "sql_query",
        "api_fetch",
        "action_propose",
    }
    schema = definition("action_propose")
    assert schema["annotations"]["readOnlyHint"] is False
    schema["name"] = "corrupted"
    assert definition("action_propose")["name"] == "action_propose"
    assert validate_args("catalog_search", {"query": "订单", "tenant_id": "spoof"}) == {
        "query": "订单"
    }
    for name, args in [
        ("catalog_search", {}),
        ("catalog_search", {"query": "x", "limit": True}),
        ("catalog_search", {"query": "x", "kinds": ["invalid"]}),
        ("catalog_search", {"query": "x", "kinds": "dataset"}),
        ("dataset_describe", {"dataset": "x", "include_sample": "true"}),
        ("dataset_describe", {"dataset": "x", "columns": ["z" * 101]}),
        ("api_fetch", {"dataset": "x", "params": []}),
        ("sql_query", {"sql": "x", "purpose": "a", "max_rows": 201}),
    ]:
        with pytest.raises(ValueError):
            validate_args(name, cast(dict[str, Any], args))


def test_output_contract_and_budget() -> None:
    output = Output(
        "ok", columns=("code",), rows=tuple(("x" * 2000,) for _ in range(200)), total=200
    )
    table = render("sql_query", output)
    assert len(table["structuredContent"]["rows"]) < 200
    assert "结果已截断" in table["content"][0]["text"]
    assert render("catalog_search", Output("catalog"))["isError"] is False
    preview = {
        "ref": "ref001",
        "summary": "操作",
        "affected_rows": None,
        "columns": ["code"],
        "rows": [[True]],
        "irreversible": True,
        "expires_at": "2027-01-01T00:00:00+00:00",
    }
    assert (
        render("action_propose", Output("preview", preview=preview))["_meta"]["zens/preview"]
        == preview
    )
    for inval in [
        {**preview, "ref": "https://evil.invalid"},
        {**preview, "detail_url": "https://evil.invalid"},
        {**preview, "summary": ""},
        {**preview, "affected_rows": True},
        {**preview, "columns": []},
        {**preview, "expires_at": "2027-01-01T00:00:00"},
        {**preview, "irreversible": "true"},
        {**preview, "rows": [[{"x": 1}]]},
    ]:
        with pytest.raises(ValueError):
            render("action_propose", Output("preview", preview=cast(dict[str, Any], inval)))
    with pytest.raises(ValueError):
        render("action_propose", Output("missing"))
    with pytest.raises(ValueError):
        render("catalog_search", Output("invalid", preview=preview))
    with pytest.raises(ValueError):
        render("catalog_search", output)
    with pytest.raises(ValueError):
        render("sql_query", replace(output, rows=((float("nan"),),)))
    with pytest.raises(ValueError):
        render("sql_query", replace(output, total=-1))
    assert error("dataset_not_found")["isError"] is True


class Harness(Tools):
    def __init__(self) -> None:
        super().__init__(cast(Database, object()), sql_query=self.query)
        self.approved = frozenset({"agent.tools", "agent.actions"})
        self.audits: list[tuple[str, int]] = []
        self.fail_audit = False
        self.query_failure = ""
        self.revoke_after_query = False

    async def scopes(self, tenant: Any, installation: Any) -> frozenset[str]:
        return self.approved

    async def query(self, caller: Caller, args: Any) -> Output:
        if self.query_failure == "timeout":
            raise TimeoutError
        if self.query_failure == "business":
            raise ToolError("dataset_not_found")
        if self.query_failure == "internal":
            raise RuntimeError("do not return private endpoint")
        if self.revoke_after_query:
            self.approved = frozenset()
        return Output("ok", columns=("c",), rows=((1,),), total=1)

    async def _audit(
        self, caller: Caller, args: Any, output: Output | None, code: str, start: float, count: int
    ) -> None:
        if self.fail_audit:
            raise StoreError("do not reveal")
        self.audits.append((code, count))


@pytest.mark.asyncio
async def test_dispatch_limits_errors_and_scope_recheck() -> None:
    h = Harness()
    c = Caller(uuid4(), uuid4(), uuid4(), uuid4(), uuid4(), "sql_query")
    args = {"sql": "SELECT 1", "purpose": "fixture"}
    assert [x["name"] for x in await h.list(c.tenant, c.installation)] == [
        "catalog_search",
        "dataset_describe",
        "sql_query",
    ]
    assert (await h.call(c, args))["structuredContent"]["rows"] == [[1]]
    assert h.audits[-1] == ("", 1)
    assert (await h.call(replace(c, name="api_fetch"), {}))["rpc_error"] == -32602
    assert (await h.call(c, {}))["isError"] is True
    for failure, code in [("timeout", "query_timeout"), ("business", "dataset_not_found")]:
        h.query_failure = failure
        assert (await h.call(c, args))["structuredContent"]["error"]["code"] == code
    h.query_failure = "internal"
    assert (await h.call(c, args)) == {"rpc_error": -32603, "code": "internal_error"}
    h.query_failure = ""
    h.fail_audit = True
    assert (await h.call(c, args)) == {"rpc_error": -32603, "code": "audit_unavailable"}
    h.fail_audit = False
    h.revoke_after_query = True
    assert (await h.call(c, args))["structuredContent"]["error"]["code"] == "tenant_suspended"
    h.revoke_after_query = False
    assert (await h.call(c, args))["isError"] is True
    h.approved = frozenset({"agent.tools"})
    for _ in range(31):
        reply = await h.call(c, args)
    assert reply["structuredContent"]["error"]["code"] == "too_many_requests"
    assert h.inflight == {}
