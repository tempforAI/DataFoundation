"""contract-tests 适配器:样例主程序桩作为 zens 一方(17 §4、§5.1 保真第 1 条)。

`produce(case, file)`:在对应场景里走桩的真实接口,返回桩产出的报文 `{"status","headers","body"}`。
`consume(case, file, msg)`:把对方报文喂给桩真实的处理路径(收请求的接口,或作为调用方解析扩展回应),
返回 `{"accepted","code","detail"}`。

用法(在 `server/` 下用 `.venv` 的解释器;`PYTHONPATH=.` 让 `tests.*` 可导入,本文件不改 sys.path,
分离守卫 R2):
`PYTHONPATH=. .venv/bin/python ../contract-tests/tools/validate.py run --side zens \
    --adapter tests/contract/zens_stub_adapter.py`;
闸门里经 `tests/contract/test_zens_stub_contract.py` 跑。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from typing import Any

from tests.contract import stub_scenarios as sc
from tests.stubs.zens_stub import Response, caller, tokens

Msg = dict[str, Any]


def _msg(resp: Response) -> Msg:
    return {"status": resp.status, "headers": dict(resp.headers), "body": resp.body}


def _jwt(token: str, part: str) -> Msg:
    header, claims, _, _ = tokens.decode_unverified(token)
    return {"status": None, "headers": {}, "body": header if part == "jose" else claims}


# ---------------------------------------------------------------- 生产方:登记与身份


def _pair(s: sc.Scenario, man: dict[str, Any] | None = None, code: str | None = None) -> Response:
    body = {"pairing_code": code or s.pairing(), "manifest": man or sc.manifest()}
    return s.call("POST", "/api/v1/open/pair", body)


def p_pair_result(case: Msg) -> Msg:
    return _msg(_pair(sc.Scenario(paired=False)))


def p_pair_error(case: Msg) -> Msg:
    code = case["id"].rsplit(".", 1)[1]
    s = sc.Scenario(paired=code == "extension_key_taken")
    man = sc.manifest()
    pairing: str | None = None
    if code == "pairing_code_invalid":
        pairing = "zp1_" + "a" * 32
    elif code == "secret_key_not_configured":
        s.stub.config.secret_key_configured = False
    elif code == "manifest_invalid":
        man["key"] = "zens"
    elif code == "scope_not_allowed":
        pairing = s.pairing(scopes=[x for x in sc.ALL_SCOPES if x != "records.write"])
    elif code == "protocol_incompatible":
        man["protocol"] = {"min": "2.0", "max": "2.1"}
    elif code == "callback_unreachable":
        s.ext.replies["health"] = (500, {"error": {"code": "internal_error", "message": "坏了"}})
    return _msg(_pair(s, man, pairing))


def p_manifest_update(case: Msg) -> Msg:
    s = sc.Scenario()
    man = sc.manifest()
    if case["id"].endswith("origin_changed"):
        man["base_url"] = "http://10.0.0.9:8700"
    return _msg(s.call("PUT", "/api/v1/open/manifest", {"manifest": man}, s.basic()))


def p_rotate(case: Msg) -> Msg:
    s = sc.Scenario()
    return _msg(s.call("POST", "/api/v1/open/client-secret/rotate", None, s.basic()))


def p_installations(case: Msg) -> Msg:
    s = sc.Scenario()
    return _msg(s.call("GET", "/api/v1/open/installations", None, s.basic()))


def p_token(case: Msg) -> Msg:
    s = sc.Scenario()
    kind = case["id"].rsplit(".", 1)[1]
    basic = s.basic()
    body: dict[str, Any] = {"grant_type": "client_credentials", "tenant_id": sc.TENANT}
    if kind == "authorization_code":
        return _msg(s.sso())
    if kind == "oauth_invalid_client":
        basic = s.basic(secret="wrong")  # noqa: S106 - 故意给错的假密钥
    elif kind == "oauth_invalid_grant":
        body = {
            "grant_type": "authorization_code",
            "code": "x" * 43,
            "redirect_uri": "https://ext.example.com/sso/callback",
            "code_verifier": "v" * 43,
        }
    elif kind == "oauth_unsupported_grant_type":
        body = {"grant_type": "password"}
    elif kind == "oauth_invalid_scope":
        body["scope"] = "openid"
    return _msg(s.call("POST", "/api/v1/oauth/token", body, basic))


def _tokens_for(kind: str) -> Any:
    s = sc.Scenario()
    if kind == "sa":
        return s.sa_token()
    if kind in ("user", "user-sso"):
        return str(s.sso().body["access_token"])
    if kind == "id":
        return str(s.sso().body["id_token"])
    if kind == "user-tool":
        s.catalog()
        caller.call_tool(s.stub, sc.INSTALLATION, sc.A, "lookup_items", {"keyword": "样例"})
        return s.ext.last("tools/call")["headers"]["Authorization"].removeprefix("Bearer ")
    if kind in ("user-action", "call-cancel"):
        pid = s.proposal()
        if kind == "user-action":
            caller.confirm(s.stub, pid)
            return s.ext.last("execute")["headers"]["Authorization"].removeprefix("Bearer ")
        caller.cancel(s.stub, pid)
        return s.ext.last("cancel")["headers"]["Authorization"].removeprefix("Bearer ")
    s.catalog()  # call / call-catalog
    return s.ext.last("tools/list")["headers"]["Authorization"].removeprefix("Bearer ")


def p_jose(case: Msg) -> Msg:
    return _jwt(_tokens_for(case["id"].rsplit(".", 1)[1]), "jose")


def p_claims(case: Msg) -> Msg:
    return _jwt(_tokens_for(case["id"].rsplit(".", 1)[1]), "claims")


def p_jwks(case: Msg) -> Msg:
    s = sc.Scenario()
    s.stub.keyring.rotate(s.stub.now())
    return _msg(s.call("GET", "/api/v1/oauth/jwks"))


def p_userinfo(case: Msg) -> Msg:
    s = sc.Scenario()
    token = str(s.sso().body["access_token"])
    return _msg(s.call("GET", "/api/v1/oauth/userinfo", None, s.bearer(token)))


def p_sso_query(case: Msg) -> Msg:
    from tests.stubs.zens_stub import registry

    s = sc.Scenario(
        granted=[x for x in sc.ALL_SCOPES if x != "openid"]
        if case["id"].endswith("error")
        else None
    )
    if case["id"].endswith("initiate"):
        return {
            "status": None,
            "headers": {},
            "body": sc.query_of(registry.launch_url(s.stub, sc.INSTALLATION)),
        }
    q = {
        "response_type": "code",
        "client_id": sc.CLIENT_ID,
        "redirect_uri": "https://ext.example.com/sso/callback",
        "scope": "openid",
        "state": "state-xyz",
        "nonce": "nonce-xyz",
        "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        "code_challenge_method": "S256",
    }
    resp = s.authorize(q)
    return {"status": None, "headers": {}, "body": sc.query_of(resp.headers["Location"])}


# ---------------------------------------------------------------- 生产方:开放读与写入


def _read(s: sc.Scenario, path: str, token: str | None = None) -> Msg:
    return _msg(s.call("GET", path, None, s.bearer(token or s.sa_token())))


def p_org(case: Msg) -> Msg:
    s = sc.Scenario(snapshot_roles=True)
    return _read(
        s,
        "/api/v1/open/org/snapshot"
        if case["id"].endswith("snapshot")
        else "/api/v1/open/org/version",
    )


def p_ontology(case: Msg) -> Msg:
    s = sc.Scenario()
    return _read(
        s,
        "/api/v1/open/ontology/version"
        if case["id"].endswith("version")
        else "/api/v1/open/ontology",
    )


def p_records(case: Msg) -> Msg:
    s = sc.Scenario()
    s.stub.load(
        {
            "extend": [
                {
                    "tenant_id": sc.TENANT,
                    "records": {
                        "sample_item": [
                            sc.item("IT-0001", "样例条目一", sc.NOW - timedelta(days=1))
                        ]
                    },
                }
            ]
        },
        replace=False,
    )
    return _read(s, "/api/v1/open/object-types/sample_item/records")


def p_changes(case: Msg) -> Msg:
    s = sc.Scenario()
    base = sc.NOW - timedelta(hours=2)
    rows = [
        sc.item("IT-0002", "样例条目二", base),
        sc.item("IT-0005", "样例条目五", base + timedelta(minutes=20)),
    ]
    gone = {"id": sc.item_id("IT-0009"), "at": (base + timedelta(minutes=10)).isoformat()}
    s.stub.load(
        {"extend": [{"tenant_id": sc.TENANT, "records": {"sample_item": rows}}], "replace": False},
        replace=False,
    )
    s.stub.tenants[sc.TENANT].deletes["sample_item"].append(
        (base + timedelta(minutes=10), gone["id"])
    )
    return _read(s, "/api/v1/open/records/changes?object=sample_item&limit=2")


def _visible_scenario(vis: dict[str, Any]) -> sc.Scenario:
    s = sc.Scenario()
    base = sc.NOW - timedelta(days=2)
    rows = [
        sc.item("IT-0002", "样例条目二", base),
        sc.item("IT-0001", "样例条目一", base + timedelta(hours=1)),
        sc.item("IT-0003", "样例条目三", base - timedelta(hours=1)),
    ]
    ext = {
        "tenant_id": sc.TENANT,
        "records": {"sample_item": rows},
        "visibility": {sc.A: {"sample_item": vis}},
    }
    s.stub.load({"extend": [ext]}, replace=False)
    return s


def p_visible(case: Msg) -> Msg:
    kind = case["id"].split("authz-visible.", 1)[1]
    ids3 = [sc.item_id(c) for c in ("IT-0001", "IT-0002", "IT-0003")]
    body: dict[str, Any] = {"mode": "list", "user_id": sc.A, "object": "sample_item"}
    vis: dict[str, Any] = {"ids": ids3}
    if kind == "check.response":
        vis = {"ids": ids3[:2]}
        body = {"mode": "check", "user_id": sc.A, "object": "sample_item", "ids": ids3}
    elif kind == "list.unrestricted":
        vis = {"unrestricted": True}
    elif kind == "list.page":
        vis = {"ids": ids3, "hidden_properties": ["internal_note"]}
        body["limit"] = 2
    elif kind == "list.identity":
        vis = {"ids": ids3[:2]}
        body["match"] = "identity"
    elif kind == "error.bad_request":
        body["mode"] = "everything"
    s = _visible_scenario(vis)
    if kind == "error.validation_failed":
        s.stub.tenants[sc.TENANT].objects["sample_item"].identity_paused = True
        body["match"] = "identity"
    return _msg(s.call("POST", "/api/v1/open/authz/visible", body, s.bearer(s.sa_token())))


def p_upsert(case: Msg) -> Msg:
    s = sc.Scenario()
    base = sc.NOW - timedelta(days=1)
    rows = [sc.item("IT-0002", "样例条目二", base), sc.item("IT-0003", "样例条目三", base)]
    s.stub.load(
        {"extend": [{"tenant_id": sc.TENANT, "records": {"sample_item": rows}}]}, replace=False
    )
    body = sc.sample("v1.0/record-upsert/upsert-request.json")
    token = s.sa_token("records.read") if case["id"].endswith("permission_denied") else s.sa_token()
    return _msg(
        s.call(
            "POST", "/api/v1/open/object-types/sample_item/records/upsert", body, s.bearer(token)
        )
    )


def p_errors(case: Msg) -> Msg:
    kind = case["id"].rsplit(".", 1)[1]
    s = sc.Scenario()
    path = "/api/v1/open/org/version"
    if kind == "unauthorized":
        return _msg(s.call("GET", path))
    token = s.sa_token("org.read ontology.read")
    if kind == "too_many_requests":
        resp = None
        for _ in range(11):  # 配对接口每 IP 每分钟 10 次(03 §2.7)
            resp = s.call("POST", "/api/v1/open/pair", {"pairing_code": "zp1_x", "manifest": {}})
        assert resp is not None
        return _msg(resp)
    if kind == "bad_request":
        path = "/api/v1/open/org/snapshot?limit=0"
    elif kind == "extension_disabled":
        s.stub.installations[sc.INSTALLATION].status = "disabled"
    elif kind == "tenant_suspended":
        s.stub.tenants[sc.TENANT].status = "suspended"
    elif kind == "extension_forbidden":
        path = "/api/v1/me"
    elif kind == "permission_denied":
        path = "/api/v1/open/object-types/sample_item/records"
    elif kind == "not_found":
        body = {
            "mode": "check",
            "user_id": sc.B,
            "object": "sample_item",
            "ids": [sc.item_id("IT-0001")],
        }
        return _msg(s.call("POST", "/api/v1/open/authz/visible", body, s.bearer(s.sa_token())))
    return _msg(s.call("GET", path, None, s.bearer(token)))


def p_notify(case: Msg) -> Msg:
    """站内通知(03 §11.3):合格投递 202;入口键不存在 422;令牌没有 notify.send 403。"""
    s = sc.notify_scenario()
    body = sc.notify_request()
    token = s.sa_token()
    if case["id"].endswith("validation_failed"):
        body["entry"] = "no_such_entry"
    elif case["id"].endswith("permission_denied"):
        token = s.sa_token("records.read")
    return _msg(s.call("POST", "/api/v1/open/notifications", body, s.bearer(token)))


# ---------------------------------------------------------------- 生产方:桩调扩展


def p_mcp_request(case: Msg) -> Msg:
    s = sc.Scenario()
    kind = case["id"]
    if kind in ("mcp.initialize.request", "mcp.tools-list.request", "headers.zens-to-ext.mcp"):
        s.catalog()
        req = s.ext.last("initialize" if "initialize" in kind else "tools/list")
    elif kind.startswith("mcp.tools-call.request"):
        s.catalog()
        caller.call_tool(
            s.stub,
            sc.INSTALLATION,
            sc.A,
            "lookup_items",
            {"keyword": "样例"},
            trial=kind.endswith("trial"),
        )
        req = s.ext.last("tools/call")
    elif kind in ("actions.execute.request", "headers.zens-to-ext"):
        caller.confirm(s.stub, s.proposal())
        req = s.ext.last("execute")
    else:
        pid = s.proposal()
        caller.cancel(s.stub, pid, "expired" if kind.endswith("expired") else "cancelled")
        req = s.ext.last("cancel")
    return {"status": None, "headers": req["headers"], "body": req["body"]}


PRODUCERS: list[tuple[str, Callable[[Msg], Msg]]] = [
    ("registry.pair.result", p_pair_result),
    ("registry.pair.error.", p_pair_error),
    ("registry.manifest-update.", p_manifest_update),
    ("registry.client-secret.rotate", p_rotate),
    ("registry.installations.page", p_installations),
    ("identity.token.", p_token),
    ("identity.jose.", p_jose),
    ("identity.claims.", p_claims),
    ("identity.jwks", p_jwks),
    ("identity.userinfo", p_userinfo),
    ("identity.sso.", p_sso_query),
    ("open-read.org.", p_org),
    ("open-read.ontology", p_ontology),
    ("open-read.records.list", p_records),
    ("open-read.records.changes", p_changes),
    ("open-read.authz-visible.", p_visible),
    ("record-upsert.", p_upsert),
    ("errors.zens.", p_errors),
    ("notify.", p_notify),
    ("mcp.", p_mcp_request),
    ("actions.", p_mcp_request),
    ("headers.zens-to-ext", p_mcp_request),
]


def produce(case: Msg, rel: str) -> Msg:
    for prefix, fn in PRODUCERS:
        if case["id"].startswith(prefix):
            return fn(case)
    raise NotImplementedError(case["id"])


def consume(case: Msg, rel: str, msg: Msg) -> Msg:
    from tests.contract import zens_stub_consume

    return zens_stub_consume.consume(case, rel, msg)
