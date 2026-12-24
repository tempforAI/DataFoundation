"""样例主程序桩:故障注入、请求记录、限流(17 §5.1「故障注入」「查询记录」;验收 17:17-08)。

契约用例(tests/contract)证明桩的报文合格;这里证明 17 §5.1 列的每一种故障都能经控制接口注入、
注入后桩的表现确实是那种故障,以及请求序列(含批大小、是否遵守 Retry-After)被如实记下。
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.contract.stub_scenarios import TENANT, Scenario
from tests.stubs.zens_stub import Request, Response

pytestmark = pytest.mark.req("17:17-08")

VERSION_PATH = "/api/v1/open/org/version"
UPSERT_PATH = "/api/v1/open/object-types/sample_item/records/upsert"


def control(sc: Scenario, method: str, path: str, body: Any = None) -> Response:
    return sc.stub.control(Request.build(method, path, {}, body, "127.0.0.1"))


def version(sc: Scenario, token: str, ip: str = "10.1.1.1") -> Response:
    return sc.call("GET", VERSION_PATH, headers=sc.bearer(token), ip=ip)


def test_status_fault_returns_injected_5xx_then_recovers() -> None:
    sc = Scenario()
    token = sc.sa_token()
    resp = control(
        sc,
        "POST",
        "/_stub/faults",
        {"route": "org_version", "kind": "status", "status": 502, "remaining": 2},
    )
    assert resp.status == 201
    first, second, third = (version(sc, token) for _ in range(3))
    assert (first.status, second.status) == (502, 502)
    assert first.body["error"]["code"] == "internal_error"
    assert third.status == 200  # remaining 用完即恢复
    assert control(sc, "GET", "/_stub/faults").body["items"][0]["remaining"] == 0


def test_status_503_uses_service_unavailable_code() -> None:
    sc = Scenario()
    token = sc.sa_token()
    control(sc, "POST", "/_stub/faults", {"route": "*", "kind": "status", "status": 503})
    resp = version(sc, token)
    assert resp.status == 503 and resp.body["error"]["code"] == "service_unavailable"
    assert control(sc, "DELETE", "/_stub/faults").status == 200
    assert version(sc, token).status == 200


def test_timeout_fault_hangs_without_answer() -> None:
    sc = Scenario()
    token = sc.sa_token()
    control(
        sc, "POST", "/_stub/faults", {"route": "org_version", "kind": "timeout", "seconds": 2.5}
    )
    resp = version(sc, token)
    # HTTP 层见 Response.hang:睡 delay 秒后断开连接、不写任何回应(server.py `_write`)
    assert resp.hang is True and resp.delay == 2.5


def test_slow_fault_delays_but_answers_normally() -> None:
    sc = Scenario()
    token = sc.sa_token()
    control(sc, "POST", "/_stub/faults", {"route": "org_version", "kind": "slow", "seconds": 4})
    resp = version(sc, token)
    assert resp.status == 200 and resp.delay == 4 and not resp.hang
    assert "authz_version" in resp.body


def test_rate_limit_fault_and_retry_after_respect_is_recorded() -> None:
    sc = Scenario()
    token = sc.sa_token()
    control(sc, "DELETE", "/_stub/requests")
    control(
        sc,
        "POST",
        "/_stub/faults",
        {"route": "org_version", "kind": "rate_limit", "retry_after": 30, "remaining": 2},
    )
    limited = version(sc, token)
    assert limited.status == 429 and limited.headers["Retry-After"] == "30"
    # 不遵守:立刻重试 → 记为 false(而且这次又被限流)
    early = version(sc, token)
    assert early.status == 429
    # 遵守:等满 30 秒再来 → 记为 true
    sc.stub.clock.advance(seconds=30)  # type: ignore[attr-defined]
    on_time = version(sc, token)
    assert on_time.status == 200
    log = [
        e
        for e in control(sc, "GET", "/_stub/requests").body["items"]
        if e["route"] == "org_version"
    ]
    assert [e["status"] for e in log] == [429, 429, 200]
    assert [e["retry_after_respected"] for e in log] == [None, False, True]
    assert all(e["method"] == "GET" and e["path"] == VERSION_PATH for e in log)
    assert [e["seq"] for e in log] == sorted(e["seq"] for e in log)


def test_retry_after_is_tracked_per_client_ip() -> None:
    sc = Scenario()
    token = sc.sa_token()
    control(
        sc, "POST", "/_stub/faults", {"route": "org_version", "kind": "rate_limit", "remaining": 1}
    )
    assert version(sc, token, ip="10.0.0.1").status == 429
    assert version(sc, token, ip="10.0.0.2").status == 200
    log = control(sc, "GET", "/_stub/requests").body["items"]
    other = [e for e in log if e["client_ip"] == "10.0.0.2"][-1]
    assert other["retry_after_respected"] is None  # 另一个来源没被限过,谈不上遵守与否


def test_request_log_records_upsert_batch_size() -> None:
    sc = Scenario()
    token = sc.sa_token()
    items = [{"data": {"code": f"IT-{n:04d}", "name": f"条目{n}"}} for n in range(7)]
    body = {"match": "$identity", "items": items}
    resp = sc.call("POST", UPSERT_PATH, body, sc.bearer(token))
    assert resp.status == 200, resp.body
    entry = control(sc, "GET", "/_stub/requests").body["items"][-1]
    assert entry["route"] == "upsert" and entry["batch_size"] == 7
    assert entry["method"] == "POST" and entry["status"] == 200


def test_unknown_route_logged_and_fault_does_not_apply() -> None:
    sc = Scenario()
    control(sc, "POST", "/_stub/faults", {"route": "*", "kind": "status", "status": 500})
    resp = sc.call("GET", "/api/v1/no-such-thing")
    assert resp.status == 404
    assert control(sc, "GET", "/_stub/requests").body["items"][-1]["route"] == "unknown"


def test_fault_kind_is_validated() -> None:
    sc = Scenario()
    resp = control(sc, "POST", "/_stub/faults", {"route": "*", "kind": "explode"})
    assert resp.status == 400
    resp = control(sc, "POST", "/_stub/faults", {"route": "*", "kind": "slow", "colour": 1})
    assert resp.status == 400


def test_installation_rate_limit_600_per_minute() -> None:
    """03 §2.7:每个安装 600 次/分钟;第 601 次 429 且带 Retry-After。"""
    sc = Scenario()
    token = sc.sa_token()
    for _ in range(600):
        assert version(sc, token).status == 200
    over = version(sc, token)
    assert over.status == 429 and int(over.headers["Retry-After"]) >= 1
    sc.stub.clock.advance(seconds=60)  # type: ignore[attr-defined]
    assert version(sc, token).status == 200


def test_client_auth_failures_limited_per_ip() -> None:
    """03 §2.7:同一 IP 每分钟只数认证失败,满 20 次后失败的请求回 429 而不是 401。

    「只数认证失败的请求」按字面理解:成功的认证不计数也不受拦(README「已知差异」记了这一口径)。"""
    sc = Scenario()
    body = {"grant_type": "client_credentials", "tenant_id": TENANT}
    bad = sc.basic(secret="zcs_wrong_" + "x" * 33)
    codes = [
        sc.call("POST", "/api/v1/oauth/token", body, bad, ip="10.9.9.9").status for _ in range(21)
    ]
    assert codes[:20] == [401] * 20 and codes[20] == 429
    assert sc.call("POST", "/api/v1/oauth/token", body, bad, ip="10.9.9.8").status == 401
    assert sc.call("POST", "/api/v1/oauth/token", body, sc.basic(), ip="10.9.9.9").status == 200


def test_reset_clears_faults_log_and_limits() -> None:
    sc = Scenario()
    control(sc, "POST", "/_stub/faults", {"route": "*", "kind": "status"})
    sc.call("GET", "/api/v1/open/org/version")
    resp = control(sc, "POST", "/_stub/reset")
    assert resp.status == 200
    assert control(sc, "GET", "/_stub/faults").body["items"] == []
    assert control(sc, "GET", "/_stub/requests").body["items"] == []
    names = {t["name"] for t in resp.body["tenants"]}
    assert names == {"测试租户一", "测试租户二"}  # 缺省装载(07 附录 A.1 + 双租户)


def test_control_paths_do_not_exist_on_api_listener() -> None:
    sc = Scenario()
    for method, path in (
        ("GET", "/_stub/state"),
        ("POST", "/_stub/faults"),
        ("POST", "/_stub/tokens"),
    ):
        resp = sc.call(method, path, {})
        assert resp.status == 404 and resp.body["error"]["code"] == "not_found"
    assert control(sc, "GET", "/_stub/nope").status == 404
