"""contract-tests 适配器的消费方一半:桩收到对方报文时怎么处理(17 §4、§5.1)。

「接受」的含义:桩把报文当作合格的协议报文走完了真实处理路径(收请求的接口回 2xx/3xx;作为调用方时
把扩展回应解析成某个协议结论,哪怕结论是「扩展说执行失败」)。反例样例要求桩拒绝并给出约定的码与细节。
"""

from __future__ import annotations

import hashlib
import json
from base64 import urlsafe_b64encode
from collections.abc import Callable
from datetime import UTC
from typing import Any

from tests.contract import stub_scenarios as sc
from tests.stubs.zens_stub import Response, caller, registry
from tests.stubs.zens_stub.state import parse_ts
from tests.support.clock import FrozenClock

Msg = dict[str, Any]


def _verdict(resp: Response, ok: tuple[int, ...] = (200, 201, 204)) -> Msg:
    if resp.status in ok:
        return {"accepted": True}
    err = (resp.body or {}).get("error", {}) if isinstance(resp.body, dict) else {}
    out: Msg = {"accepted": False, "code": err.get("code")}
    details = err.get("details")
    if isinstance(details, dict) and isinstance(details.get("problems"), list):
        out["detail"] = {"problem_code": [p["code"] for p in details["problems"]]}
    elif details is not None:
        out["detail"] = details
    return out


# ---------------------------------------------------------------- 桩收请求


def c_manifest(case: Msg, msg: Msg) -> Msg:
    ctx = case.get("context") or {}
    s = sc.Scenario(mode=ctx.get("mode", "single_tenant"), paired=ctx.get("op") == "update")
    if ctx.get("op") == "update":
        return _verdict(
            s.call("PUT", "/api/v1/open/manifest", {"manifest": msg["body"]}, s.basic())
        )
    body = {"pairing_code": s.pairing(), "manifest": msg["body"]}
    return _verdict(s.call("POST", "/api/v1/open/pair", body))


def c_pair_request(case: Msg, msg: Msg) -> Msg:
    s = sc.Scenario(paired=False)
    body = msg["body"]
    code = body.get("pairing_code") if isinstance(body, dict) else None
    s.pairing(code=code)
    return _verdict(s.call("POST", "/api/v1/open/pair", body))


def c_manifest_update(case: Msg, msg: Msg) -> Msg:
    s = sc.Scenario()
    return _verdict(s.call("PUT", "/api/v1/open/manifest", msg["body"], s.basic()))


def c_token_request(case: Msg, msg: Msg) -> Msg:
    body = msg["body"]
    s = sc.Scenario()
    if body.get("grant_type") == "client_credentials":
        _retarget_tenant(s, body["tenant_id"])
    else:
        challenge = (
            urlsafe_b64encode(hashlib.sha256(body["code_verifier"].encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        inst = s.stub.installations[sc.INSTALLATION]
        registry.issue_code(
            s.stub,
            inst,
            sc.A,
            body["redirect_uri"],
            challenge,
            "n-1",
            ["openid", "records.read"],
            code=body["code"],
        )
    return _verdict(s.call("POST", "/api/v1/oauth/token", body, s.basic()))


def _retarget_tenant(s: sc.Scenario, tenant_id: str) -> None:
    """样例里的租户 id 是随机实例化的:把场景租户换成这个 id(数据与安装一并搬过去)。"""
    stub = s.stub
    tenant = stub.tenants.pop(sc.TENANT)
    tenant.id = tenant_id
    stub.tenants[tenant_id] = tenant
    for inst in stub.installations.values():
        inst.tenant_id = tenant_id
    for client in stub.clients.values():
        client.tenant_id = tenant_id
    for member in tenant.members.values():
        member.tenant_id = tenant_id


def c_authorize(case: Msg, msg: Msg) -> Msg:
    from tests.contract.stub_scenarios import client_seed

    s = sc.Scenario(paired=False)
    seed = client_seed()
    seed["id"] = msg["body"]["client_id"]
    s.stub.load({"clients": [seed]}, replace=False)
    query = {k: v for k, v in msg["body"].items()}
    return _verdict(s.authorize(query), ok=(302,))


def c_visible_request(case: Msg, msg: Msg) -> Msg:
    s = sc.Scenario()
    body = msg["body"]
    tenant = s.stub.tenants[sc.TENANT]
    from tests.stubs.zens_stub.state import Member

    uid = body.get("user_id")
    if isinstance(uid, str):
        tenant.members[uid] = Member(id=uid, tenant_id=sc.TENANT, name="样例用户")
    return _verdict(s.call("POST", "/api/v1/open/authz/visible", body, s.bearer(s.sa_token())))


def c_upsert_request(case: Msg, msg: Msg) -> Msg:
    s = sc.Scenario()
    return _verdict(
        s.call(
            "POST",
            "/api/v1/open/object-types/sample_item/records/upsert",
            msg["body"],
            s.bearer(s.sa_token()),
        )
    )


def c_notify_request(case: Msg, msg: Msg) -> Msg:
    s = sc.notify_scenario()
    resp = s.call("POST", "/api/v1/open/notifications", msg["body"], s.bearer(s.sa_token()))
    out = _verdict(resp, ok=(202,))
    details = out.get("detail")
    if isinstance(details, list):
        # 422 validation_failed 的 details 是 [{field, message}];
        # 结论里按字段名列出,对上用例的 reject_detail.field
        out["detail"] = {"field": [d.get("field") for d in details if isinstance(d, dict)]}
    return out


def c_tools_changed(case: Msg, msg: Msg) -> Msg:
    s = sc.Scenario()
    return _verdict(
        s.call("POST", "/api/v1/open/tools/changed", msg["body"], s.bearer(s.sa_token()))
    )


# ---------------------------------------------------------------- 桩作为调用方解析扩展回应


def c_initialize(case: Msg, msg: Msg) -> Msg:
    s = sc.Scenario()
    s.ext.replies["initialize"] = (msg["status"], msg["body"])
    catalog = s.catalog()
    return (
        {"accepted": catalog["status"] == "ok"}
        if catalog["status"] == "ok"
        else {"accepted": False, "code": catalog["error"]}
    )


def c_tools_list(case: Msg, msg: Msg) -> Msg:
    granted = (case.get("context") or {}).get("granted_scopes")
    s = sc.Scenario(
        granted=[x for x in sc.ALL_SCOPES if not x.startswith("agent.")] + granted
        if granted
        else None
    )
    s.ext.replies["tools/list"] = (msg["status"], msg["body"])
    catalog = s.catalog()
    if catalog["status"] != "ok":
        return {"accepted": False, "code": catalog["error"]}
    if catalog["rejected"]:
        return {"accepted": False, "code": catalog["rejected"][0]["reason"]}
    return {"accepted": True}


def c_tool_result(case: Msg, msg: Msg) -> Msg:
    s = sc.Scenario()
    s.catalog()
    s.ext.replies["tools/call"] = (msg["status"], msg["body"])
    if case["id"] == "headers.ext-response":
        s.ext.replies["tools/call"] = (200, sc.sample("v1.0/mcp/tools-call-result-text.json"))
        s.ext.headers["tools/call"] = dict(msg["headers"])
    out = caller.call_tool(s.stub, sc.INSTALLATION, sc.A, "lookup_items", {"keyword": "样例"})
    if case["id"] == "headers.ext-response":
        got = s.stub.calls[-1].get("x_request_id")
        return {"accepted": got == msg["headers"].get("X-Request-ID") and "result" in out}
    if "result" in out:
        return {"accepted": True}
    err = out["error"]
    parsed = (
        err.get("rpc_code") is not None or (err.get("detail") or {}).get("rpc_code") is not None
    )
    return {"accepted": parsed or err["code"] == "external_tool_error", "code": err["code"]}


def c_batch(case: Msg, msg: Msg) -> Msg:
    reply = caller.Reply(
        msg["status"],
        {"Content-Type": "application/json; charset=utf-8"},
        json.dumps(msg["body"]).encode(),
    )
    try:
        out = caller.parse_rpc(reply, None, "样例扩展")
    except caller.CallFailure as err:
        return {"accepted": False, "code": err.code}
    return {"accepted": out["kind"] == "error"}


def c_preview(case: Msg, msg: Msg) -> Msg:
    ctx = case.get("context") or {}
    now = parse_ts(ctx["now"]).astimezone(UTC)
    s = sc.Scenario()
    s.stub.clock = FrozenClock(now)
    s.catalog()
    s.ext.replies["tools/call"] = (msg["status"], msg["body"])
    out = caller.call_tool(
        s.stub,
        sc.INSTALLATION,
        sc.A,
        "propose_change",
        {"item_code": "IT-0012", "new_status": "停用"},
    )
    if "proposal" in out:
        return {"accepted": True}
    return {"accepted": False, "code": out["error"]["code"], "detail": out["error"].get("detail")}


def c_execute(case: Msg, msg: Msg) -> Msg:
    s = sc.Scenario()
    pid = s.proposal()
    s.ext.replies["execute"] = (msg["status"], msg["body"])
    caller.confirm(s.stub, pid)
    reply = caller.Reply(
        msg["status"], {"Content-Type": "application/json"}, json.dumps(msg["body"]).encode()
    )
    verdict = caller.execute_verdict(reply)
    return {
        "accepted": verdict["valid"],
        "code": None if verdict["valid"] else "extension_bad_response",
    }


def c_cancel(case: Msg, msg: Msg) -> Msg:
    s = sc.Scenario()
    pid = s.proposal()
    s.ext.replies["cancel"] = (msg["status"], msg["body"])
    out = caller.cancel(s.stub, pid)
    return {"accepted": bool(out["valid"] and out["done"])}


def c_health(case: Msg, msg: Msg) -> Msg:
    s = sc.Scenario()
    s.ext.replies["health"] = (msg["status"], msg["body"])
    out = caller.health(s.stub, sc.manifest(), "1.0")
    return {"accepted": out["ok"], "code": out.get("reason")}


def c_page_headers(case: Msg, msg: Msg) -> Msg:
    return {"accepted": caller.page_headers_ok(msg["headers"])}


CONSUMERS: list[tuple[str, Callable[[Msg, Msg], Msg]]] = [
    ("registry.manifest.", c_manifest),
    ("registry.pair.request", c_pair_request),
    ("registry.manifest-update.request", c_manifest_update),
    ("identity.token.request.", c_token_request),
    ("identity.sso.authorize", c_authorize),
    ("open-read.authz-visible.", c_visible_request),
    ("record-upsert.request", c_upsert_request),
    ("mcp.tools-changed.request", c_tools_changed),
    ("notify.request", c_notify_request),
    ("mcp.initialize.response", c_initialize),
    ("mcp.tools-list.", c_tools_list),
    ("mcp.tools-call.", c_tool_result),
    ("headers.ext-response.page", c_page_headers),
    ("headers.ext-response", c_tool_result),
    ("mcp.batch.response", c_batch),
    ("actions.preview.", c_preview),
    ("actions.execute.", c_execute),
    ("errors.ext.", c_execute),
    ("actions.cancel.", c_cancel),
    ("health.", c_health),
]


def consume(case: Msg, rel: str, msg: Msg) -> Msg:
    for prefix, fn in CONSUMERS:
        if case["id"].startswith(prefix):
            return fn(case, msg)
    raise NotImplementedError(case["id"])
