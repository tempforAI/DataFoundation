"""样例主程序桩作为调用方:拉目录、调工具、执行与取消、熔断、健康检查
(17 §5.1「主动调用」;03 §9.3、§9.5、§2.8、§13;17:17-08)。

扩展端用契约场景里的进程内假扩展(tests/contract/stub_scenarios.FakeExtension),
这样能精确控制扩展的回应(含超时),并检查桩发出去的请求头与令牌声明。
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from tests.contract.stub_scenarios import (
    CLIENT_ID,
    INSTALLATION,
    TENANT,
    A,
    Scenario,
    sample,
)
from tests.stubs.zens_stub import Request, Response, caller

pytestmark = pytest.mark.req("17:17-08")


def control(sc: Scenario, method: str, path: str, body: Any = None) -> Response:
    return sc.stub.control(Request.build(method, path, {}, body, "127.0.0.1"))


class Down:
    """传输层失败(连不上 / 超时)的假扩展。"""

    def __init__(self, kind: str = "timeout") -> None:
        self.kind = kind
        self.count = 0

    def send(self, *args: Any, **kwargs: Any) -> caller.Reply:
        self.count += 1
        raise caller.TransportError(self.kind, "injected")


def tool(sc: Scenario, name: str = "lookup_items", **meta: Any) -> dict[str, Any]:
    body = {
        "installation_id": INSTALLATION,
        "user_id": A,
        "tool": name,
        "arguments": {"keyword": "IT", "tenant_id": "x"},
        **meta,
    }
    resp = control(sc, "POST", "/_stub/calls/tool", body)
    assert resp.status == 200, resp.body
    out: dict[str, Any] = resp.body
    return out


def test_catalog_pull_initializes_then_lists_with_call_token() -> None:
    sc = Scenario()
    resp = control(sc, "POST", "/_stub/calls/catalog", {"installation_id": INSTALLATION})
    assert resp.status == 200 and resp.body["status"] == "ok"
    assert [t["name"] for t in resp.body["tools"]] == ["lookup_items", "propose_change"]
    names = [r["name"] for r in sc.ext.requests]
    assert names == ["initialize", "tools/list"]
    listed = sc.ext.last("tools/list")
    assert listed["headers"]["Idempotency-Key"].startswith("catalog:")
    assert listed["headers"]["MCP-Protocol-Version"] == "2025-06-18"
    out = control(sc, "GET", "/_stub/outbound").body["items"]
    assert out[-1]["token_header"]["typ"] == "zens-call+jwt"
    assert out[-1]["token_claims"]["pur"] == "catalog"
    assert "Authorization" not in out[-1]["headers"]  # 记录里不留令牌原文


def test_tools_changed_notification_triggers_catalog_pull() -> None:
    sc = Scenario()
    body = sample("v1.0/mcp/tools-changed-request.json")
    resp = sc.call("POST", "/api/v1/open/tools/changed", body, sc.bearer(sc.sa_token()))
    assert resp.status == 204
    assert [r["name"] for r in sc.ext.requests][-1] == "tools/list"
    assert control(sc, "GET", "/_stub/outbound").body["notifications"]


def test_tool_call_meta_headers_and_reserved_params() -> None:
    sc = Scenario()
    sc.catalog()
    control(sc, "POST", "/_stub/config", {"timezone": "America/New_York"})
    out = tool(sc, turn_id="turn-1", trial=True)
    assert "result" in out, out
    req = sc.ext.last("tools/call")
    meta = req["body"]["params"]["_meta"]
    assert meta["zens/turn_id"] == "turn-1" and meta["zens/trial"] is True
    assert meta["zens/agent_version"] is None and meta["zens/tenant_id"] == TENANT
    assert meta["zens/timezone"] == "America/New_York"
    assert "tenant_id" not in req["body"]["params"]["arguments"]  # 保留参数不下发
    assert req["headers"]["Idempotency-Key"].startswith("tool:turn-1:")
    claims = control(sc, "GET", "/_stub/outbound").body["items"][-1]["token_claims"]
    assert (claims["pur"], claims["trn"], claims["tcl"]) == ("tool", "turn-1", "lookup_items")
    assert claims["sub"] == A and claims["cid"] == CLIENT_ID


def test_tool_result_normalized_within_limits() -> None:
    sc = Scenario()
    sc.catalog()
    big = copy.deepcopy(sample("v1.0/mcp/tools-call-result-table.json"))
    sc_table = big["result"]["structuredContent"]
    row = sc_table["rows"][0]
    sc_table["rows"] = [copy.deepcopy(row) for _ in range(500)]
    sc.ext.replies["tools/call"] = (200, big)
    out = tool(sc)
    assert "result" in out, out
    table = out["result"].get("table")
    assert table is not None and len(table["rows"]) <= caller.ROW_LIMIT
    assert caller._size(out["result"]) <= caller.RESULT_LIMIT


@pytest.mark.parametrize(
    ("reply", "status", "err"),
    [
        ((500, {"error": "boom"}), 503, "extension_unavailable"),
        ((302, None), 503, "extension_unavailable"),  # 不跟随 3xx,按失败计(03 §13.1)
        ((401, None), 502, "extension_bad_response"),
        # id 不是请求里的 id(假扩展只改写非空 id,所以用 null 造「没带回原 id」)
        ((200, {"jsonrpc": "2.0", "id": None, "result": {}}), 502, "extension_bad_response"),
        ((200, b"not json"), 502, "extension_bad_response"),
    ],
)
def test_tool_call_error_mapping(reply: tuple[int, Any], status: int, err: str) -> None:
    sc = Scenario()
    sc.catalog()
    sc.ext.replies["tools/call"] = reply
    out = tool(sc)
    assert out["error"]["status"] == status and out["error"]["code"] == err


def test_breaker_opens_after_five_failures_and_half_opens() -> None:
    """03 §2.8:连续 5 次失败 → 打开 30 秒,期间不外呼;到期半开只放一个探测,成功即关。"""
    sc = Scenario()
    sc.catalog()
    good = sc.stub.transport
    down = Down()
    sc.stub.transport = down
    for _ in range(5):
        assert tool(sc)["error"]["code"] == "extension_unavailable"
    assert down.count == 5
    assert tool(sc)["error"]["code"] == "extension_unavailable"
    assert down.count == 5  # 熔断打开:没有外呼
    sc.stub.clock.advance(seconds=31)  # type: ignore[attr-defined]
    sc.stub.transport = good
    assert "result" in tool(sc)
    assert sc.stub.breakers[INSTALLATION].state == "closed"


def test_breaker_reopens_with_doubling_up_to_300s() -> None:
    sc = Scenario()
    sc.catalog()
    sc.stub.transport = Down()
    for _ in range(5):
        tool(sc)
    waits = []
    for _ in range(6):
        br = sc.stub.breakers[INSTALLATION]
        waits.append(br.open_seconds)
        sc.stub.clock.advance(seconds=br.open_seconds)  # type: ignore[attr-defined]
        tool(sc)  # 半开探测失败 → 加倍再开
    assert waits == [30, 60, 120, 240, 300, 300]


def test_execute_running_then_poll_reuses_idempotency_key() -> None:
    sc = Scenario()
    pid = sc.proposal()
    running = sample("v1.0/actions/execute-response-running.json")
    sc.ext.replies["execute"] = (200, running)
    first = control(sc, "POST", "/_stub/calls/confirm", {"proposal_id": pid}).body
    assert first["status"] == "executing"
    key1 = sc.ext.last("execute")["headers"]["Idempotency-Key"]
    jti1 = control(sc, "GET", "/_stub/outbound").body["items"][-1]["token_claims"]["jti"]
    sc.ext.replies["execute"] = (200, sample("v1.0/actions/execute-response-succeeded.json"))
    done = control(sc, "POST", "/_stub/calls/poll", {"proposal_id": pid}).body
    assert done["status"] == "executed"
    assert sc.ext.last("execute")["headers"]["Idempotency-Key"] == key1 == pid
    claims = control(sc, "GET", "/_stub/outbound").body["items"][-1]["token_claims"]
    assert claims["jti"] != jti1 and (claims["pur"], claims["act"]) == ("action", "execute")


def test_execute_replay_sends_same_jti_on_purpose() -> None:
    sc = Scenario()
    pid = sc.proposal()
    sc.ext.replies["execute"] = (200, sample("v1.0/actions/execute-response-running.json"))
    control(sc, "POST", "/_stub/calls/confirm", {"proposal_id": pid})
    control(sc, "POST", "/_stub/calls/poll", {"proposal_id": pid, "replay": True})
    jtis = [
        c["token_claims"]["jti"]
        for c in control(sc, "GET", "/_stub/outbound").body["items"]
        if c["url"].endswith("/execute")
    ]
    assert len(jtis) == 2 and jtis[0] == jtis[1]


def test_execute_transport_timeout_keeps_executing() -> None:
    sc = Scenario()
    pid = sc.proposal()
    sc.stub.transport = Down()
    out = control(sc, "POST", "/_stub/calls/confirm", {"proposal_id": pid}).body
    assert out["status"] == "executing"  # 结果未知(§9.5.3 第 9 步)


def test_confirm_after_expiry_and_cancel_expired() -> None:
    sc = Scenario()
    pid = sc.proposal()
    control(sc, "POST", "/_stub/proposals/expire", {"proposal_id": pid})
    out = control(sc, "POST", "/_stub/calls/confirm", {"proposal_id": pid}).body
    assert out == {"status": "expired", "code": "proposal_decided"}
    cancel = control(
        sc, "POST", "/_stub/calls/cancel", {"proposal_id": pid, "reason": "expired"}
    ).body
    assert cancel["done"] is True and cancel["status"] == "cancelled"
    req = sc.ext.last("cancel")
    assert req["body"] == {"proposal_id": pid, "reason": "expired"}
    assert req["headers"]["Idempotency-Key"] == pid
    claims = control(sc, "GET", "/_stub/outbound").body["items"][-1]["token_claims"]
    assert (claims["pur"], claims["act"]) == ("cancel", "cancel")


def test_cancel_404_preview_not_found_counts_as_done() -> None:
    sc = Scenario()
    pid = sc.proposal()
    sc.ext.replies["cancel"] = (
        404,
        sample("v1.0/actions/execute-error-404-preview_not_found.json"),
    )
    out = control(sc, "POST", "/_stub/calls/cancel", {"proposal_id": pid}).body
    assert out["done"] is True and out["status"] == "not_found"


def test_confirm_on_revoked_installation_fails_without_call() -> None:
    sc = Scenario()
    pid = sc.proposal()
    control(sc, "POST", f"/_stub/installations/{INSTALLATION}", {"status": "revoked"})
    before = len(sc.ext.requests)
    out = control(sc, "POST", "/_stub/calls/confirm", {"proposal_id": pid}).body
    assert out["status"] == "failed" and len(sc.ext.requests) == before


@pytest.mark.parametrize(
    ("ext", "reason"),
    [
        (Down("timeout"), "timeout"),
        (Down("denied"), "denied"),
    ],
)
def test_health_transport_failures(ext: Down, reason: str) -> None:
    sc = Scenario()
    sc.stub.transport = ext
    out = control(sc, "POST", "/_stub/calls/health", {"installation_id": INSTALLATION}).body
    assert out == {"ok": False, "reason": reason}


def test_health_ok_and_bad_body() -> None:
    sc = Scenario()
    out = control(sc, "POST", "/_stub/calls/health", {"installation_id": INSTALLATION}).body
    assert out["ok"] is True
    sc.ext.replies["health"] = (200, {"status": "ok"})
    out = control(sc, "POST", "/_stub/calls/health", {"installation_id": INSTALLATION}).body
    assert out == {"ok": False, "reason": "bad_body"}
    sc.ext.replies["health"] = (500, None)
    out = control(sc, "POST", "/_stub/calls/health", {"installation_id": INSTALLATION}).body
    assert out == {"ok": False, "reason": "http_status", "status": 500}


def test_launch_url_for_menu() -> None:
    sc = Scenario()
    out = control(sc, "POST", "/_stub/launch", {"installation_id": INSTALLATION}).body
    assert out["url"].startswith("https://") and f"client_id={CLIENT_ID}" in out["url"]
