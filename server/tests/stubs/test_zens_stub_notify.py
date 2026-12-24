"""样例主程序桩:站内通知投递 `POST /api/v1/open/notifications`。

对应 03 §11.2–§11.3,以及 §11.8 集成用例在桩里的对应。

桩要像真主程序一样解析收件人、去重、限流、逐字段报错,数据基座后续的订阅投递(经站内通知)才能拿它当
对端;验收 17:17-08(桩保真)。报文形状另由 test_notify_samples.py 与 contract-tests 守住。
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.contract.stub_scenarios import (
    DEPT,
    INSTALLATION,
    SERVICE,
    TENANT,
    A,
    B,
    Scenario,
    notify_request,
    notify_scenario,
)
from tests.stubs.zens_stub import Request, Response
from tests.stubs.zens_stub.state import Member

pytestmark = pytest.mark.req("17:17-08")

PATH = "/api/v1/open/notifications"


def post(s: Scenario, body: Any, token: str | None = None) -> Response:
    return s.call("POST", PATH, body, s.bearer(token or s.sa_token()))


def inbox(s: Scenario) -> list[dict[str, Any]]:
    resp = s.stub.control(Request.build("GET", "/_stub/inbox", {}, None, "127.0.0.1"))
    assert resp.status == 200
    return list(resp.body["items"])


def body_for(recipients: dict[str, list[str]], key: str = "k-1") -> dict[str, Any]:
    return {"recipients": recipients, "title": "标题", "dedupe_key": key}


def add_member(s: Scenario, uid: str, dept: str | None = None, **kw: Any) -> None:
    s.stub.tenants[TENANT].members[uid] = Member(
        id=uid, tenant_id=TENANT, name=uid, department_id=dept, **kw
    )


def test_three_rules_resolve_to_active_members_only() -> None:
    s = notify_scenario()
    # 用户规则里点名停用成员乙与服务账号:都不收(03 §11.8);甲经三条规则命中,合并后只算一次
    rules = {"user_ids": [A, B, SERVICE], "roles": ["sample_reader"], "departments": [DEPT]}
    body = body_for(rules)
    resp = post(s, body)
    assert resp.status == 202 and resp.body == {"accepted": 1, "duplicates": 0}
    [row] = inbox(s)
    assert row["user_id"] == A and row["kind"] == "extension"
    assert row["source_key"] == f"ext:{INSTALLATION}:k-1"
    assert row["tenant_id"] == TENANT and row["body"] == "" and row["entry"] is None


def test_departments_include_children() -> None:
    s = notify_scenario()
    tenant = s.stub.tenants[TENANT]
    tenant.departments.append({"id": "child", "parent_id": DEPT, "name": "下级", "code": "C"})
    tenant.departments.append({"id": "grand", "parent_id": "child", "name": "再下级", "code": "G"})
    add_member(s, "m-child", "child")
    add_member(s, "m-grand", "grand")
    add_member(s, "m-off", "grand", status="disabled")
    resp = post(s, body_for({"departments": [DEPT]}))
    assert resp.body == {"accepted": 3, "duplicates": 0}
    assert sorted(r["user_id"] for r in inbox(s)) == sorted([A, "m-child", "m-grand"])


def test_same_dedupe_key_counts_duplicates_without_rewrite() -> None:
    s = notify_scenario()
    first = post(s, notify_request())
    assert first.status == 202 and first.body == {"accepted": 1, "duplicates": 0}
    again = post(s, notify_request())
    assert again.status == 202 and again.body == {"accepted": 0, "duplicates": 1}
    add_member(s, "m-new", DEPT)
    third = post(s, notify_request())
    assert third.body == {"accepted": 1, "duplicates": 1}
    rows = inbox(s)
    assert len(rows) == 2 and {r["source_key"] for r in rows} == {
        f"ext:{INSTALLATION}:sample:item:IT-0001:2027-01-05"
    }
    assert rows[0]["entry"] == "main" and rows[0]["path"] == "/app/items/IT-0001"


def test_field_rules_report_every_bad_field() -> None:
    s = notify_scenario()
    body = {
        "recipients": {"user_ids": []},
        "title": " ",
        "body": "x" * 1001,
        "entry": "nope",
        "path": "no-slash",
        "dedupe_key": "a b",
    }
    resp = post(s, body)
    assert resp.status == 422 and resp.body["error"]["code"] == "validation_failed"
    fields = [d["field"] for d in resp.body["error"]["details"]]
    assert fields == ["recipients", "title", "body", "entry", "path", "dedupe_key"]
    assert inbox(s) == []


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"recipients": {"roles": ["r"] * 21}}, "recipients"),
        ({"title": "t" * 101}, "title"),
        ({"dedupe_key": "k" * 129}, "dedupe_key"),
        ({"path": "/" + "p" * 500}, "path"),
    ],
)
def test_upper_bounds(change: dict[str, Any], field: str) -> None:
    s = notify_scenario()
    resp = post(s, {**notify_request(), **change})
    assert resp.status == 422
    assert [d["field"] for d in resp.body["error"]["details"]] == [field]


def test_boundaries_accepted() -> None:
    s = notify_scenario()
    body = {
        **notify_request(),
        "title": " " + "t" * 100 + " ",
        "body": "b" * 1000,
        "dedupe_key": "k" * 128,
    }
    body["path"] = "/" + "p" * 499
    assert post(s, body).status == 202
    assert inbox(s)[0]["title"] == "t" * 100


def test_more_than_500_recipients_rejected() -> None:
    s = notify_scenario()
    for i in range(500):
        add_member(s, f"m-{i:03d}", DEPT)
    resp = post(s, body_for({"departments": [DEPT]}))
    assert resp.status == 422
    assert resp.body["error"]["details"][0]["field"] == "recipients"
    assert inbox(s) == []


@pytest.mark.parametrize(
    "body",
    [
        {**notify_request(), "priority": "high"},
        {**notify_request(), "recipients": {"user_ids": [A], "groups": ["g"]}},
        {**notify_request(), "title": 1},
        {**notify_request(), "recipients": {"user_ids": "all"}},
        [notify_request()],
    ],
)
def test_shape_errors_are_bad_request(body: Any) -> None:
    s = notify_scenario()
    resp = post(s, body)
    assert resp.status == 400 and resp.body["error"]["code"] == "bad_request"


def test_scope_required_and_user_token_never_carries_it() -> None:
    s = notify_scenario()
    resp = post(s, notify_request(), s.sa_token("records.read"))
    assert resp.status == 403
    assert resp.body["error"]["details"] == {"missing": "scope:notify.send"}
    # 安装没批准 notify.send:服务账号令牌同样拿不到这个范围
    plain = Scenario()
    resp = post(plain, notify_request())
    assert resp.status == 403 and resp.body["error"]["code"] == "permission_denied"


def test_rate_limit_60_per_minute() -> None:
    s = notify_scenario()
    token = s.sa_token()
    for i in range(60):
        assert post(s, body_for({"user_ids": [A]}, f"k-{i}"), token).status == 202
    resp = post(s, body_for({"user_ids": [A]}, "k-61"), token)
    assert resp.status == 429 and int(resp.headers["Retry-After"]) >= 1


def test_reset_clears_inbox() -> None:
    s = notify_scenario()
    post(s, notify_request())
    assert len(inbox(s)) == 1
    s.stub.control(Request.build("POST", "/_stub/reset", {}, None, "127.0.0.1"))
    assert inbox(s) == []
