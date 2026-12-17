"""样例主程序桩:状态变更与「签发任意令牌」。

对应 17 §5.1「状态变更」「签发任意令牌」「时钟偏移」;验收 17:17-08。

每条用例经控制接口 `/_stub/*` 改状态,再从 API 侧验证扩展看到的效果——与后续包的用法一致。
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.contract.stub_scenarios import (
    CLIENT_ID,
    INSTALLATION,
    SECRET,
    TENANT,
    A,
    Scenario,
    manifest,
)
from tests.stubs.zens_stub import Request, Response, StubConfig, ZensStub, default_seed, ids
from tests.stubs.zens_stub import tokens as tk
from tests.support.clock import FrozenClock

pytestmark = pytest.mark.req("17:17-08")

VERSION = "/api/v1/open/org/version"
VISIBLE = "/api/v1/open/authz/visible"
UPSERT = "/api/v1/open/object-types/sample_item/records/upsert"


def control(sc: Scenario, method: str, path: str, body: Any = None) -> Response:
    return sc.stub.control(Request.build(method, path, {}, body, "127.0.0.1"))


def forge(sc: Scenario, **kw: Any) -> str:
    resp = control(sc, "POST", "/_stub/tokens", {"installation_id": INSTALLATION, **kw})
    assert resp.status == 200, resp.body
    return str(resp.body["token"])


def get(sc: Scenario, path: str, token: str) -> Response:
    return sc.call("GET", path, headers=sc.bearer(token))


def code(resp: Response) -> str:
    return str(resp.body["error"]["code"])


# ---------------------------------------------------------------- 签发任意令牌


def test_forged_good_tokens_pass() -> None:
    sc = Scenario()
    assert get(sc, VERSION, forge(sc, kind="sa")).status == 200
    user = forge(sc, kind="user", user_id=A, scopes=["org.read"])
    assert get(sc, VERSION, user).status == 200


@pytest.mark.security
@pytest.mark.parametrize(
    ("change", "status", "err"),
    [
        ({"flip_signature_byte": 5}, 401, "unauthorized"),
        ({"header": {"alg": "none"}}, 401, "unauthorized"),
        ({"header": {"typ": "JWT"}}, 401, "unauthorized"),
        ({"header": {"kid": "zk_20000101_deadbeef"}}, 401, "unauthorized"),
        ({"remove": ["exp"]}, 401, "unauthorized"),
        ({"remove": ["iid"]}, 401, "unauthorized"),
        ({"claims": {"iss": "https://evil.example.com"}}, 401, "unauthorized"),
        ({"claims": {"aud": ["other-api"]}}, 401, "unauthorized"),
        ({"lifetime": -120}, 401, "unauthorized"),  # 过期超出 60 秒容差
        ({"claims": {"scope": "openid"}}, 403, "permission_denied"),
        ({"header": {"alg": "HS256"}}, 404, "not_found"),  # 登录令牌调 Extension 路由
    ],
)
def test_tampered_tokens_rejected(change: dict[str, Any], status: int, err: str) -> None:
    sc = Scenario()
    resp = get(sc, VERSION, forge(sc, kind="sa", **change))
    assert (resp.status, code(resp)) == (status, err)


def test_permission_denied_names_missing_scope() -> None:
    sc = Scenario()
    resp = get(sc, VERSION, forge(sc, kind="sa", claims={"scope": "openid"}))
    assert resp.body["error"]["details"] == {"missing": "scope:org.read"}


def test_forged_call_token_is_not_accepted_on_api() -> None:
    """主程序 → 扩展的调用令牌(zens-call+jwt)不能反过来调主程序。"""
    sc = Scenario()
    resp = get(sc, VERSION, forge(sc, kind="call", pur="catalog"))
    assert resp.status == 401


def test_token_clock_offset_shifts_issuance() -> None:
    sc = Scenario()
    assert control(sc, "POST", "/_stub/clock", {"token_offset_seconds": -3600}).status == 200
    old = sc.sa_token()
    _, claims, _, _ = tk.decode_unverified(old)
    assert claims["iat"] == int(sc.stub.now().timestamp()) - 3600
    assert get(sc, VERSION, old).status == 401  # 签发即过期:扩展侧也应识别
    control(sc, "POST", "/_stub/clock", {"token_offset_seconds": 30})
    _, claims, _, _ = tk.decode_unverified(sc.sa_token())
    assert claims["iat"] == int(sc.stub.now().timestamp()) + 30


def test_key_rotation_publishes_both_keys_and_signs_with_new() -> None:
    sc = Scenario()
    before = sc.sa_token()
    old_kid = tk.decode_unverified(before)[0]["kid"]
    assert control(sc, "POST", "/_stub/keys/rotate").status == 200
    after = sc.sa_token()
    new_kid = tk.decode_unverified(after)[0]["kid"]
    assert new_kid != old_kid
    jwks = sc.call("GET", "/api/v1/oauth/jwks")
    kids = [k["kid"] for k in jwks.body["keys"]]
    assert {old_kid, new_kid} <= set(kids) and kids == sorted(kids)
    assert jwks.headers["Cache-Control"] == "public, max-age=3600"
    assert get(sc, VERSION, before).status == 200 and get(sc, VERSION, after).status == 200


def test_rotate_keys_requires_configured_secret_key() -> None:
    sc = Scenario()
    control(sc, "POST", "/_stub/config", {"secret_key_configured": False})
    resp = control(sc, "POST", "/_stub/keys/rotate")
    assert (resp.status, code(resp)) == (409, "secret_key_not_configured")


# ---------------------------------------------------------------- 状态变更


def test_authz_version_bump_visible_to_extension() -> None:
    sc = Scenario()
    token = sc.sa_token()
    v1 = get(sc, VERSION, token).body["authz_version"]
    resp = control(sc, "POST", f"/_stub/tenants/{TENANT}/authz-version/bump")
    assert resp.body["authz_version"] == v1 + 1
    assert get(sc, VERSION, token).body["authz_version"] == v1 + 1


def test_disabled_member_token_rejected_and_version_bumped() -> None:
    sc = Scenario()
    token = forge(sc, kind="user", user_id=A, scopes=["org.read"])
    v1 = get(sc, VERSION, sc.sa_token()).body["authz_version"]
    control(sc, "POST", f"/_stub/tenants/{TENANT}/members/{A}", {"status": "disabled"})
    assert get(sc, VERSION, token).status == 401
    assert get(sc, VERSION, sc.sa_token()).body["authz_version"] == v1 + 1


def test_password_change_invalidates_older_user_tokens() -> None:
    sc = Scenario()
    token = forge(sc, kind="user", user_id=A, scopes=["org.read"])
    sc.stub.clock.advance(seconds=5)  # type: ignore[attr-defined]
    control(sc, "POST", f"/_stub/tenants/{TENANT}/members/{A}", {"password_changed_at": "now"})
    assert get(sc, VERSION, token).status == 401


@pytest.mark.parametrize(
    ("path", "body", "err"),
    [
        (f"/_stub/installations/{INSTALLATION}", {"status": "revoked"}, "extension_disabled"),
        (f"/_stub/clients/{CLIENT_ID}", {"status": "disabled"}, "extension_disabled"),
        (f"/_stub/tenants/{TENANT}", {"status": "suspended"}, "tenant_suspended"),
    ],
)
def test_disable_installation_client_or_tenant(path: str, body: dict[str, Any], err: str) -> None:
    sc = Scenario()
    token = sc.sa_token()
    assert control(sc, "POST", path, body).status == 200
    resp = get(sc, VERSION, token)
    assert (resp.status, code(resp)) == (403, err)


def test_revoked_installation_cannot_get_new_tokens() -> None:
    sc = Scenario()
    control(sc, "POST", f"/_stub/installations/{INSTALLATION}", {"status": "revoked"})
    body = {"grant_type": "client_credentials", "tenant_id": TENANT}
    resp = sc.call("POST", "/api/v1/oauth/token", body, sc.basic())
    assert resp.status >= 400


def test_narrowed_grant_drops_scope_from_effective_tokens() -> None:
    sc = Scenario()
    token = sc.sa_token()
    scopes = ["openid", "records.read"]
    control(sc, "POST", f"/_stub/installations/{INSTALLATION}", {"granted_scopes": scopes})
    resp = get(sc, VERSION, token)
    assert (resp.status, resp.body["error"]["details"]) == (403, {"missing": "scope:org.read"})


def test_supported_protocols_drive_negotiation() -> None:
    sc = Scenario()
    man = manifest()
    resp = sc.call("PUT", "/api/v1/open/manifest", {"manifest": man}, sc.basic())
    assert resp.status == 200 and resp.body["protocol_version"] == "1.0"
    control(sc, "POST", "/_stub/config", {"supported": ["2.0"]})
    resp = sc.call("PUT", "/api/v1/open/manifest", {"manifest": man}, sc.basic())
    assert (resp.status, code(resp)) == (422, "protocol_incompatible")
    assert resp.body["error"]["details"]["supported"] == ["2.0"]


def test_unknown_config_key_rejected() -> None:
    sc = Scenario()
    resp = control(sc, "POST", "/_stub/config", {"colour": "red"})
    assert resp.status == 400
    resp = control(sc, "POST", "/_stub/config", {"timezone": "Europe/Berlin"})
    assert resp.body["timezone"] == "Europe/Berlin"


def test_secret_rotation_keeps_previous_for_grace_period() -> None:
    sc = Scenario()
    control(sc, "POST", "/_stub/config", {"secret_grace_seconds": 120})
    resp = sc.call("POST", "/api/v1/open/client-secret/rotate", None, sc.basic())
    assert resp.status == 200
    new = resp.body["client_secret"]
    body = {"grant_type": "client_credentials", "tenant_id": TENANT}
    assert sc.call("POST", "/api/v1/oauth/token", body, sc.basic(secret=SECRET)).status == 200
    assert sc.call("POST", "/api/v1/oauth/token", body, sc.basic(secret=new)).status == 200
    sc.stub.clock.advance(seconds=121)  # type: ignore[attr-defined]
    old = sc.call("POST", "/api/v1/oauth/token", body, sc.basic(secret=SECRET))
    assert (old.status, code(old)) == (401, "oauth_invalid_client")
    assert old.headers["WWW-Authenticate"] == 'Basic realm="zens"'
    assert sc.call("POST", "/api/v1/oauth/token", body, sc.basic(secret=new)).status == 200


# ---------------------------------------------------------------- 可见集合与识别方式


def visible_list(sc: Scenario, token: str, **kw: Any) -> Response:
    body = {"mode": "list", "object": "sample_item", "user_id": A, **kw}
    return sc.call("POST", VISIBLE, body, sc.bearer(token))


def test_synthetic_visible_ids_page_through_20001() -> None:
    """07:E-93 场景用:可见集合 20001 个编号,按 5000 一页翻完,编号不重不漏且确定。"""
    sc = Scenario()
    resp = control(
        sc,
        "POST",
        "/_stub/visibility",
        {
            "tenant_id": TENANT,
            "user_id": A,
            "object": "sample_item",
            "view": True,
            "synthetic_count": 20001,
        },
    )
    assert resp.status == 200
    token = sc.sa_token()
    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        resp = visible_list(sc, token, cursor=cursor) if cursor else visible_list(sc, token)
        assert resp.status == 200, resp.body
        seen += resp.body["items"]
        pages += 1
        cursor = resp.body["next_cursor"]
        if cursor is None:
            break
    assert pages == 5 and len(seen) == 20001 and len(set(seen)) == 20001
    again = visible_list(sc, token).body["items"][:3]
    assert again == seen[:3]


def test_visible_list_timeout_fault_on_authz_route() -> None:
    sc = Scenario()
    control(
        sc, "POST", "/_stub/faults", {"route": "authz_visible", "kind": "timeout", "seconds": 1}
    )
    resp = visible_list(sc, sc.sa_token())
    assert resp.hang is True


def test_cursor_bound_to_subject() -> None:
    sc = Scenario()
    control(
        sc,
        "POST",
        "/_stub/visibility",
        {
            "tenant_id": TENANT,
            "user_id": A,
            "object": "sample_item",
            "view": True,
            "synthetic_count": 30,
        },
    )
    token = sc.sa_token()
    cursor = visible_list(sc, token, limit=10).body["next_cursor"]
    resp = visible_list(sc, token, cursor=cursor, match="identity")
    assert resp.status in (400, 422)


def test_identity_pause_blocks_identity_list_and_upsert() -> None:
    """09:09-05 识别方式暂停 → 可见集合 identity 与 upsert `$identity` 都回 422。"""
    sc = Scenario()
    token = sc.sa_token()
    assert visible_list(sc, token, match="identity").status == 200
    path = f"/_stub/tenants/{TENANT}/objects/sample_item"
    assert control(sc, "POST", path, {"identity_paused": True}).status == 200
    resp = visible_list(sc, token, match="identity")
    assert (resp.status, code(resp)) == (422, "validation_failed")
    assert resp.body["error"]["details"][0]["field"] == "match"
    up = sc.call(
        "POST", UPSERT, {"match": "$identity", "items": [{"data": {"code": "X"}}]}, sc.bearer(token)
    )
    assert (up.status, code(up)) == (422, "validation_failed")


def test_deleted_record_appears_in_changes() -> None:
    sc = Scenario()
    token = sc.sa_token()
    up = sc.call(
        "POST",
        UPSERT,
        {"match": "$identity", "items": [{"data": {"code": "IT-9", "name": "九"}}]},
        sc.bearer(token),
    )
    rid = up.body["results"][0]["id"]
    resp = control(
        sc,
        "POST",
        "/_stub/records/delete",
        {"tenant_id": TENANT, "object": "sample_item", "id": rid},
    )
    assert resp.status == 200
    sc.stub.clock.advance(seconds=120)  # type: ignore[attr-defined]
    changes = get(sc, "/api/v1/open/records/changes?object=sample_item", token)
    assert changes.status == 200, changes.body
    ops = {(c["op"], c["id"]) for c in changes.body["items"]}
    assert ("delete", rid) in ops


# ---------------------------------------------------------------- 缺省装载


def test_default_seed_matches_07_appendix_a1() -> None:
    stub = ZensStub(FrozenClock(), StubConfig())
    stub.load(default_seed())
    i = ids()
    t1 = stub.tenants[i["T1"]]
    assert set(t1.members) == {i["U"], i["U2"], i["U3"], i["A"]}
    assert {r for r in t1.records["work_order"]} == {i["R1"], i["R2"], i["R3"]}
    assert set(t1.visibility[(i["U"], "work_order")].ids) == {i["R1"], i["R2"]}
    assert set(t1.visibility[(i["U2"], "work_order")].ids) == {i["R3"]}
    assert i["T2"] in stub.tenants and stub.current_user == (i["T1"], i["U"])
    assert ids() == i  # 编号稳定:同名同 id
