"""测试控制接口 `/_stub/*`(17 §5.1「测试控制接口」)。

只挂在控制监听上(`server.py` 只绑本机回环);API 监听上同名路径一律 404。
路由一览见 README「控制接口」。
"""

from __future__ import annotations

import copy
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from tests.stubs.zens_stub import caller, registry, signer, tokens
from tests.stubs.zens_stub.app import Fault, route
from tests.stubs.zens_stub.http import Request, Response, StubError, json_body, json_object
from tests.stubs.zens_stub.state import Visibility, iso

if TYPE_CHECKING:
    from tests.stubs.zens_stub.app import ZensStub


def _body(request: Request) -> dict[str, Any]:
    body = json_body(request, required=False)
    if body is None:
        return {}
    if not isinstance(body, dict):
        raise StubError("bad_request", "请求体须是 JSON 对象")
    return body


def _tenant(stub: ZensStub, tid: str) -> Any:
    tenant = stub.tenants.get(tid)
    if tenant is None:
        raise StubError("not_found", f"租户 {tid} 不存在")
    return tenant


def ok(value: Any = None) -> Response:
    return Response(200, {"ok": True} if value is None else value)


# ---------------------------------------------------------------- 装载与状态


def load(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    body = _body(request)
    stub.load(body, replace=bool(body.get("replace", True)))
    return ok(summary(stub))


def reset(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    from tests.stubs.zens_stub.seeds import default_seed

    stub.faults.clear()
    stub.log.clear()
    stub.calls.clear()
    stub.limiter.reset()
    stub.blocked.clear()
    stub.token_offset = 0
    stub.load(default_seed())
    return ok(summary(stub))


def summary(stub: ZensStub) -> dict[str, Any]:
    return {
        "tenants": [
            {
                "id": t.id,
                "name": t.name,
                "status": t.status,
                "authz_version": t.authz_version,
                "members": len(t.members),
            }
            for t in stub.tenants.values()
        ],
        "clients": [
            {
                "id": c.id,
                "tenant_id": c.tenant_id,
                "status": c.status,
                "key": (c.manifest or {}).get("key"),
            }
            for c in stub.clients.values()
        ],
        "installations": [
            {
                "id": i.id,
                "tenant_id": i.tenant_id,
                "client_id": i.client_id,
                "status": i.status,
                "scopes": i.granted_scopes,
                "service_account_id": i.service_account_id,
                "catalog": i.catalog,
            }
            for i in stub.installations.values()
        ],
        "keys": stub.keyring.listing(),
        "config": {
            "mode": stub.config.mode,
            "timezone": stub.config.timezone,
            "supported": stub.config.supported,
            "secret_key_configured": stub.config.secret_key_configured,
            "secret_grace_seconds": stub.config.secret_grace_seconds,
        },
        "token_offset": stub.token_offset,
    }


def state(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    return ok(summary(stub))


def pairing_code(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    return Response(201, registry.create_pairing(stub, _body(request)))


def current_user(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    body = json_object(request, {"tenant_id", "user_id"})
    if body.get("user_id") is None:
        stub.current_user = None
    else:
        _tenant(stub, body["tenant_id"]).members[body["user_id"]]
        stub.current_user = (body["tenant_id"], body["user_id"])
    return ok()


def config(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    """改部署级配置:时区、桩支持的协议版本集合、部署形态、签名密钥是否配置、旧密钥宽限、外呼超时。"""
    body = _body(request)
    for name, value in body.items():
        if not hasattr(stub.config, name):
            raise StubError("bad_request", f"不认识的配置 {name}")
        setattr(stub.config, name, value)
    return ok(summary(stub)["config"])


def bump(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    tenant = _tenant(stub, params["tid"])
    tenant.bump()
    return ok({"authz_version": tenant.authz_version})


def tenant_update(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    tenant = _tenant(stub, params["tid"])
    body = json_object(request, {"status", "name"})
    for key, value in body.items():
        setattr(tenant, key, value)
    return ok()


def member_update(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    """停用成员、改部门或角色;权限相关的改动让权限版本加一(与主程序同口径)。"""
    tenant = _tenant(stub, params["tid"])
    member = tenant.members.get(params["uid"])
    if member is None:
        raise StubError("not_found", "成员不存在")
    body = json_object(
        request, {"status", "department_id", "roles", "identity", "password_changed_at"}
    )
    for key, value in body.items():
        if key == "password_changed_at":
            value = stub.now() if value == "now" else value
        setattr(member, key, value)
    tenant.bump()
    return ok()


def installation_update(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    inst = stub.installations.get(params["iid"])
    if inst is None:
        raise StubError("not_found", "安装不存在")
    body = json_object(request, {"status", "granted_scopes"})
    if "status" in body:
        inst.status = body["status"]
    if "granted_scopes" in body:
        inst.granted_scopes = signer.ordered(body["granted_scopes"])
        inst.catalog["fetched_at"] = None
    inst.updated_at = stub.now()
    stub.tenants[inst.tenant_id].bump()
    return ok()


def client_update(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    client = stub.clients.get(params["cid"])
    if client is None:
        raise StubError("not_found", "登记不存在")
    body = json_object(request, {"status", "allowed_scopes", "private_network"})
    for key, value in body.items():
        setattr(client, key, value)
    return ok()


def install(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    """平台启用某平台级登记到某租户
    (03 §4.3 `PUT /platform/tenants/{id}/extensions/{client_id}`)。"""
    body = json_object(request, {"tenant_id", "granted_scopes", "service_account"})
    client = stub.clients.get(params["cid"])
    if client is None or client.status in ("pairing", "revoked"):
        raise StubError("extension_not_found", "登记不可用")
    inst = registry.install(stub, client, body["tenant_id"], body.get("granted_scopes"), body)
    return Response(
        201, {"installation_id": inst.id, "service_account_id": inst.service_account_id}
    )


def rotate_keys(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    if not stub.config.secret_key_configured:
        raise StubError("secret_key_not_configured", "主程序没有配置签名密钥")
    stub.keyring.rotate(stub.now())
    return ok(stub.keyring.listing())


def object_update(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    """识别方式暂停等(09:09-05)。"""
    tenant = _tenant(stub, params["tid"])
    obj = tenant.objects.get(params["key"])
    if obj is None:
        raise StubError("object_type_not_found", "对象不存在")
    body = json_object(request, {"identity", "identity_paused", "unique", "paused_unique"})
    for key, value in body.items():
        setattr(obj, key, value)
    return ok()


def set_visibility(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    """改某用户在某对象上的可见集合;`synthetic_count` 造大量可见编号(07:E-93)。"""
    body = _body(request)
    tenant = _tenant(stub, body["tenant_id"])
    fields = {k: v for k, v in body.items() if k in Visibility.__dataclass_fields__}
    tenant.visibility[(body["user_id"], body["object"])] = Visibility(**fields)
    if body.get("bump", True):
        tenant.bump()
    return ok({"authz_version": tenant.authz_version})


def delete_record(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    body = json_object(request, {"tenant_id", "object", "id"})
    tenant = _tenant(stub, body["tenant_id"])
    if tenant.records.get(body["object"], {}).pop(body["id"], None) is None:
        raise StubError("not_found", "记录不存在")
    tenant.deletes.setdefault(body["object"], []).append((stub.now(), body["id"]))
    return ok()


def clock(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    """签发令牌时刻的偏移(秒,可为负)。"""
    body = json_object(request, {"token_offset_seconds"})
    stub.token_offset = int(body.get("token_offset_seconds", 0))
    return ok({"token_offset": stub.token_offset})


# ---------------------------------------------------------------- 故障与记录


def add_fault(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    body = json_object(request, {"route", "kind", "status", "seconds", "retry_after", "remaining"})
    if body.get("kind") not in ("timeout", "status", "rate_limit", "slow"):
        raise StubError("bad_request", "kind 取 timeout、status、rate_limit、slow")
    fault = Fault(**body)
    stub.faults.append(fault)
    return Response(201, fault.view())


def list_faults(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    return ok({"items": [f.view() for f in stub.faults]})


def clear_faults(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    stub.faults.clear()
    return ok()


def requests(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    return ok({"items": copy.deepcopy(stub.log)})


def clear_requests(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    stub.log.clear()
    stub.blocked.clear()
    return ok()


def outbound(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    return ok({"items": copy.deepcopy(stub.calls), "notifications": list(stub.notifications)})


def inbox(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    """扩展投进来的站内通知(03 §11;每人一条,含 source_key 与 user_id)。"""
    return ok({"items": copy.deepcopy(stub.inbox)})


# ---------------------------------------------------------------- 签发任意令牌


def forge(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    """`kind` 取 sa / user / id / call;先按 03 签一个合格令牌,再按 `header`、`claims`、`remove`、
    `flip_signature_byte` 篡改(17 §5.1「签发任意令牌」)。"""
    body = _body(request)
    inst = stub.installations.get(body.get("installation_id", ""))
    if inst is None:
        raise StubError("not_found", "安装不存在")
    kind = body.get("kind", "sa")
    tenant = stub.tenants[inst.tenant_id]
    user = tenant.members.get(body.get("user_id", ""))
    extra = body.get("claims_base", {})
    if kind == "sa":
        good, _ = signer.sa_token(stub, inst, body.get("scopes") or inst.granted_scopes)
    elif kind in ("user", "id") and user is None:
        raise StubError("not_found", "成员不存在")
    elif kind == "user" and user is not None:
        scopes = body.get("scopes") or signer.tool_scopes(inst)
        good, _ = signer.user_token(stub, inst, user, body.get("pur", "sso"), scopes, extra)
    elif kind == "id" and user is not None:
        good = signer.id_token(stub, inst, user, body.get("nonce", "n"))
    else:
        good, _ = signer.call_token(stub, inst, body.get("pur", "catalog"), extra)
    if not any(
        k in body for k in ("header", "claims", "remove", "flip_signature_byte", "lifetime")
    ):
        return ok({"token": good})
    header, claims, _, _ = tokens.decode_unverified(good)
    header.update(body.get("header", {}))
    if "lifetime" in body:
        claims["exp"] = claims["iat"] + int(body["lifetime"])
    claims.update(body.get("claims", {}))
    for name in body.get("remove", []):
        claims.pop(name, None)
    token = tokens.forge(stub.keyring, stub.now(), header, claims, body.get("flip_signature_byte"))
    return ok({"token": token})


# ---------------------------------------------------------------- 主动调用(锁外)


def call_catalog(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    body = json_object(request, {"installation_id"})
    return ok(copy.deepcopy(caller.pull_catalog(stub, body["installation_id"])))


def call_tool(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    body = _body(request)
    meta = {
        k: v
        for k, v in body.items()
        if k not in ("installation_id", "user_id", "tool", "arguments")
    }
    out = caller.call_tool(
        stub,
        body["installation_id"],
        body["user_id"],
        body["tool"],
        body.get("arguments", {}),
        **meta,
    )
    return ok(out)


def call_confirm(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    body = json_object(request, {"proposal_id", "replay"})
    return ok(caller.confirm(stub, body["proposal_id"], bool(body.get("replay", False))))


def call_poll(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    body = json_object(request, {"proposal_id", "replay"})
    return ok(caller.poll(stub, body["proposal_id"], bool(body.get("replay", False))))


def call_cancel(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    body = json_object(request, {"proposal_id", "reason", "replay"})
    return ok(
        caller.cancel(
            stub,
            body["proposal_id"],
            body.get("reason", "cancelled"),
            bool(body.get("replay", False)),
        )
    )


def call_health(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    body = json_object(request, {"installation_id"})
    inst = stub.installations[body["installation_id"]]
    client = stub.clients[inst.client_id]
    return ok(caller.health(stub, client.manifest or {}, client.protocol_version or "1.0"))


def expire_proposal(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    """把变更单的到期时刻拨到现在(配合取消通知 reason = expired 的用例)。"""
    body = json_object(request, {"proposal_id"})
    prop = stub.proposals[body["proposal_id"]]
    prop.expires_at = stub.now() - timedelta(seconds=1)
    return ok({"expires_at": iso(prop.expires_at)})


def launch(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    body = json_object(request, {"installation_id", "menu_key"})
    return ok(
        {"url": registry.launch_url(stub, body["installation_id"], body.get("menu_key", "main"))}
    )


CONTROL_ROUTES = [
    route("launch", "POST", "/_stub/launch", launch),
    route("load", "POST", "/_stub/load", load),
    route("reset", "POST", "/_stub/reset", reset),
    route("state", "GET", "/_stub/state", state),
    route("pairing_code", "POST", "/_stub/pairing-codes", pairing_code),
    route("current_user", "POST", "/_stub/current-user", current_user),
    route("config", "POST", "/_stub/config", config),
    route("bump", "POST", "/_stub/tenants/{tid}/authz-version/bump", bump),
    route("tenant", "POST", "/_stub/tenants/{tid}", tenant_update),
    route("member", "POST", "/_stub/tenants/{tid}/members/{uid}", member_update),
    route("object", "POST", "/_stub/tenants/{tid}/objects/{key}", object_update),
    route("installation", "POST", "/_stub/installations/{iid}", installation_update),
    route("client", "POST", "/_stub/clients/{cid}", client_update),
    route("install", "POST", "/_stub/clients/{cid}/install", install),
    route("rotate_keys", "POST", "/_stub/keys/rotate", rotate_keys),
    route("visibility", "POST", "/_stub/visibility", set_visibility),
    route("delete_record", "POST", "/_stub/records/delete", delete_record),
    route("clock", "POST", "/_stub/clock", clock),
    route("add_fault", "POST", "/_stub/faults", add_fault),
    route("list_faults", "GET", "/_stub/faults", list_faults),
    route("clear_faults", "DELETE", "/_stub/faults", clear_faults),
    route("requests", "GET", "/_stub/requests", requests),
    route("clear_requests", "DELETE", "/_stub/requests", clear_requests),
    route("outbound", "GET", "/_stub/outbound", outbound),
    route("inbox", "GET", "/_stub/inbox", inbox),
    route("forge", "POST", "/_stub/tokens", forge),
    route("expire_proposal", "POST", "/_stub/proposals/expire", expire_proposal),
    route("call_catalog", "POST", "/_stub/calls/catalog", call_catalog, locked=False),
    route("call_tool", "POST", "/_stub/calls/tool", call_tool, locked=False),
    route("call_confirm", "POST", "/_stub/calls/confirm", call_confirm, locked=False),
    route("call_poll", "POST", "/_stub/calls/poll", call_poll, locked=False),
    route("call_cancel", "POST", "/_stub/calls/cancel", call_cancel, locked=False),
    route("call_health", "POST", "/_stub/calls/health", call_health, locked=False),
]
