"""登记、配对、身份接口(03 §4.3、§6.3、§2.3、§9.7 的 `tools/changed`)。"""

from __future__ import annotations

import base64
import copy
import hashlib
import ipaddress
import re
import secrets
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from tests.stubs.zens_stub import auth, manifest, signer
from tests.stubs.zens_stub.app import route
from tests.stubs.zens_stub.http import (
    Request,
    Response,
    StubError,
    as_dict,
    int_param,
    json_object,
)
from tests.stubs.zens_stub.state import AuthCode, Client, Installation, Member, iso

if TYPE_CHECKING:
    from tests.stubs.zens_stub.app import ZensStub

PAIRING_TTL = timedelta(minutes=10)  # 03 §1.3「配对码有效期 10 分钟」
CODE_TTL = timedelta(seconds=60)  # 授权码 60 秒(17 §5.1)
VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
PRINTABLE = re.compile(r"^[\x21-\x7e]+$")
ENDPOINTS = {
    "token": "/api/v1/oauth/token",
    "jwks": "/api/v1/oauth/jwks",
    "userinfo": "/api/v1/oauth/userinfo",
    "authorize_page": "/oauth/authorize",
    "open_api": "/api/v1/open",
}


def new_secret() -> str:
    return "zcs_" + base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()


def new_pairing_code() -> str:
    # zp1_ + 20 字节随机数的小写 base32,无填充,32 字符(03 §1.2)
    return "zp1_" + base64.b32encode(secrets.token_bytes(20)).decode().lower().rstrip("=")


# ---------------------------------------------------------------- 装载与控制用的辅助


def create_pairing(stub: ZensStub, raw: dict[str, Any]) -> dict[str, Any]:
    """生成配对码(所有者或平台在主程序里做的事;桩经控制接口做)。`code` 可指定,便于样例回放。"""
    now = stub.now()
    scopes = list(raw.get("scopes") or manifest.SCOPES)
    bad = [s for s in scopes if s not in manifest.SCOPES]
    if not scopes or bad or len(set(scopes)) != len(scopes):
        raise StubError(
            "validation_failed", "scopes 不合格", [{"field": "scopes", "message": "取值"}]
        )
    code = raw.get("code") or new_pairing_code()
    client = Client(
        id=raw.get("client_id") or auth.new_id(),
        tenant_id=raw.get("tenant_id"),
        name=raw.get("name", "样例扩展"),
        status="pairing",
        allowed_scopes=signer.ordered(scopes),
        private_network=bool(raw.get("private_network", False)),
        created_at=now,
        pairing_hash=auth.digest(code),
        pairing_expires=now + PAIRING_TTL,
        replace_installation_id=raw.get("replace_installation_id"),
    )
    stub.clients[client.id] = client
    return {
        "client_id": client.id,
        "pairing_code": code,
        "expires_at": iso(client.pairing_expires or now),
        "scopes": client.allowed_scopes,
        "private_network": client.private_network,
    }


def seed_client(stub: ZensStub, raw: dict[str, Any]) -> Client:
    """直接装载一个已配对的登记(含安装与服务账号),省去配对流程。"""
    now = stub.now()
    man = copy.deepcopy(raw["manifest"])
    client = Client(
        id=raw["id"],
        tenant_id=raw.get("tenant_id"),
        name=man.get("name", "扩展"),
        status=raw.get("status", "active"),
        allowed_scopes=signer.ordered(raw.get("allowed_scopes") or man.get("scopes", [])),
        private_network=bool(raw.get("private_network", True)),
        created_at=now,
        manifest=man,
        protocol_version=raw.get("protocol_version", "1.0"),
        secret_hash=auth.digest(raw["secret"]) if raw.get("secret") else None,
        paired_at=now,
    )
    stub.clients[client.id] = client
    for inst in raw.get("installations", []):
        install(stub, client, inst["tenant_id"], inst.get("granted_scopes"), inst)
    return client


def install(
    stub: ZensStub,
    client: Client,
    tenant_id: str,
    granted: list[str] | None,
    raw: dict[str, Any] | None = None,
) -> Installation:
    """建安装连同服务账号(03 §4.3 第 10 步、§5);权限版本加一。"""
    raw = raw or {}
    tenant = stub.tenants.get(tenant_id)
    if tenant is None:
        raise StubError("not_found", "租户不存在")
    man = client.manifest or {}
    sa = raw.get("service_account") or {}
    member = Member(
        id=sa.get("id") or auth.new_id(),
        tenant_id=tenant_id,
        name=sa.get("name") or f"{man.get('name', client.name)}(服务账号)",
        kind="service",
        roles=list(sa.get("roles", [])),
    )
    tenant.members[member.id] = member
    inst = Installation(
        id=raw.get("id") or auth.new_id(),
        tenant_id=tenant_id,
        client_id=client.id,
        key=man.get("key", ""),
        status=raw.get("status", "active"),
        granted_scopes=signer.ordered(granted if granted is not None else man.get("scopes", [])),
        service_account_id=member.id,
        updated_at=stub.now(),
        catalog={"status": "never", "tools": [], "rejected": [], "fetched_at": None, "error": ""},
    )
    stub.installations[inst.id] = inst
    tenant.bump()
    return inst


def issue_code(
    stub: ZensStub,
    inst: Installation,
    user_id: str,
    redirect_uri: str,
    challenge: str,
    nonce: str,
    scope: list[str],
    code: str | None = None,
) -> str:
    code = code or base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    stub.auth_codes[auth.digest(code)] = AuthCode(
        code_hash=auth.digest(code),
        client_id=inst.client_id,
        installation_id=inst.id,
        tenant_id=inst.tenant_id,
        user_id=user_id,
        redirect_uri=redirect_uri,
        challenge=challenge,
        nonce=nonce,
        scope=signer.ordered(scope),
        expires=stub.now() + CODE_TTL,
    )
    return code


# ---------------------------------------------------------------- 配对(03 §4.3 判定顺序)


def _pair_checks(stub: ZensStub, request: Request) -> tuple[Client, dict[str, Any], str, Check]:
    """第 1–8 步(读与判定,在锁里)。"""
    now = stub.now()
    stub.limiter.check("pair", request.client_ip, 10, now)
    body = json_object(request, {"pairing_code", "manifest"})
    code, man = body.get("pairing_code"), as_dict(body.get("manifest"))
    if not isinstance(code, str) or "manifest" not in body:
        raise StubError("bad_request", "须有 pairing_code 与 manifest")
    check = manifest.validate(body["manifest"], stub.config.mode, stub.config.supported)
    if "too_large" in check.codes():
        raise _manifest_invalid(check)
    client = next(
        (
            c
            for c in stub.clients.values()
            if c.status == "pairing"
            and c.pairing_hash == auth.digest(code)
            and c.pairing_expires is not None
            and now < c.pairing_expires
        ),
        None,
    )
    if client is None:
        raise StubError("pairing_code_invalid", "配对码无效、已过期或已使用")
    if check.problems:
        raise _manifest_invalid(check)
    extra = [s for s in man["scopes"] if s not in client.allowed_scopes]
    if extra:
        raise StubError("scope_not_allowed", "清单申请了未被允许的范围", {"scopes": extra})
    agreed = manifest.negotiate(stub.config.supported, man["protocol"])
    if agreed is None:
        raise _incompatible(stub, man)
    if _key_taken(stub, client, man["key"]):
        raise StubError("extension_key_taken", f"扩展键 {man['key']} 已被占用")
    if not stub.config.secret_key_configured:
        raise StubError("secret_key_not_configured", "主程序没有配置签名密钥")
    return client, man, agreed, check


Check = manifest.Check


def _manifest_invalid(check: Check) -> StubError:
    return StubError("manifest_invalid", "清单不合格", {"problems": check.problems})


def _incompatible(stub: ZensStub, man: dict[str, Any]) -> StubError:
    offered = {"min": man["protocol"].get("min"), "max": man["protocol"].get("max")}
    details = {"supported": list(stub.config.supported), "offered": offered}
    return StubError("protocol_incompatible", "没有双方都支持的协议版本", details)


def _key_taken(stub: ZensStub, client: Client, key: str) -> bool:
    if client.tenant_id is None:
        return any(
            c.tenant_id is None
            and c.id != client.id
            and c.status != "revoked"
            and (c.manifest or {}).get("key") == key
            for c in stub.clients.values()
        )
    return any(
        i.tenant_id == client.tenant_id
        and i.key == key
        and i.status != "revoked"
        and i.id != client.replace_installation_id
        for i in stub.installations.values()
    )


def _private(host: str) -> bool:
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return host in ("localhost",) or host.endswith(".local") or host.endswith(".internal")
    return addr.is_private or addr.is_loopback or addr.is_link_local


def probe(
    stub: ZensStub, client: Client, man: dict[str, Any], version: str
) -> dict[str, Any] | None:
    """健康检查探活(§13.6,3 秒);返回 None 表示通过,否则返回 `callback_unreachable` 的 details。"""
    from tests.stubs.zens_stub import caller

    host = urlsplit(man["base_url"]).hostname or ""
    if _private(host) and not client.private_network:
        return {"reason": "denied", "category": "private_network"}
    outcome = caller.health(stub, man, version)
    if outcome["ok"]:
        return None
    details: dict[str, Any] = {"reason": outcome["reason"]}
    if outcome.get("status") is not None:
        details["status"] = outcome["status"]
    return details


def pair(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    with stub.lock:
        client, man, agreed, check = _pair_checks(stub, request)
    failure = probe(stub, client, man, agreed)  # 第 9 步在锁(事务)外
    if failure is not None:
        raise StubError("callback_unreachable", "扩展的健康检查不通", failure)
    with stub.lock:
        now = stub.now()
        if (
            client.status != "pairing"
            or not client.pairing_expires
            or now >= client.pairing_expires
        ):
            raise StubError("pairing_code_invalid", "配对码无效、已过期或已使用")
        stub.keyring.active(now)
        secret = new_secret()
        client.manifest = copy.deepcopy(man)
        client.protocol_version = agreed
        client.secret_hash = auth.digest(secret)
        client.status = "active"
        client.pairing_hash = None
        client.paired_at = now
        installs: list[Installation] = []
        if client.tenant_id is not None:
            installs.append(_install_or_replace(stub, client, man))
        result = {
            "client_id": client.id,
            "client_secret": secret,
            "issuer": "zens",
            "protocol_version": agreed,
            "scopes": {
                "requested": signer.ordered(man["scopes"]),
                "allowed": client.allowed_scopes,
            },
            "endpoints": dict(ENDPOINTS),
            "timezone": stub.config.timezone,
            "installations": [_pair_install(i) for i in installs],
            "manifest_warnings": check.warnings,
        }
    if "agent.tools" in man["scopes"]:
        for inst in installs:
            stub.defer(_refresh_later(stub, inst.id))  # 第 11 步:提交后异步拉一次目录
    return Response(201, result)


def _install_or_replace(stub: ZensStub, client: Client, man: dict[str, Any]) -> Installation:
    old = stub.installations.get(client.replace_installation_id or "")
    if old is None or old.status == "revoked":
        return install(stub, client, client.tenant_id or "", man["scopes"])
    prev = stub.clients.get(old.client_id)
    if prev is not None:
        prev.status = "revoked"
    old.client_id = client.id
    old.granted_scopes = signer.ordered(set(old.granted_scopes) & set(man["scopes"]))
    old.updated_at = stub.now()
    stub.tenants[old.tenant_id].bump()
    return old


def _pair_install(inst: Installation) -> dict[str, Any]:
    return {
        "tenant_id": inst.tenant_id,
        "installation_id": inst.id,
        "key": inst.key,
        "scopes": inst.granted_scopes,
        "service_account_id": inst.service_account_id,
        "status": inst.status,
    }


def _refresh_later(stub: ZensStub, installation_id: str) -> Any:
    def task() -> None:
        from tests.stubs.zens_stub import caller

        caller.pull_catalog(stub, installation_id)

    return task


# ---------------------------------------------------------------- ExtClient 路由


def manifest_update(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    client = auth.ext_client(stub, request)
    body = json_object(request)
    man = as_dict(body.get("manifest"))
    check = manifest.validate(
        body.get("manifest"), stub.config.mode, stub.config.supported, client.manifest, "update"
    )
    if check.problems:
        raise _manifest_invalid(check)
    extra = [s for s in man["scopes"] if s not in client.allowed_scopes]
    if extra:
        raise StubError("scope_not_allowed", "清单申请了未被允许的范围", {"scopes": extra})
    agreed = manifest.negotiate(stub.config.supported, man["protocol"])
    if agreed is None:
        raise _incompatible(stub, man)
    client.manifest = copy.deepcopy(man)
    client.protocol_version = agreed
    if client.status == "incompatible":
        client.status = "active"
    for inst in stub.installations.values():
        if inst.client_id == client.id:
            inst.granted_scopes = signer.ordered(set(inst.granted_scopes) & set(man["scopes"]))
            inst.catalog["fetched_at"] = None  # 目录标为过期(03 §9.3.3)
            inst.updated_at = stub.now()
    return Response(
        200,
        {
            "protocol_version": agreed,
            "status": client.status,
            "scopes": {
                "requested": signer.ordered(man["scopes"]),
                "allowed": client.allowed_scopes,
            },
            "manifest_warnings": check.warnings,
        },
    )


def rotate_secret(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    client = auth.ext_client(stub, request)
    now = stub.now()
    secret = new_secret()
    # 再次轮换时上一个旧密钥立即作废:只保留一个旧密钥(03 §4.3「密钥轮换」)
    client.prev_secret_hash = client.secret_hash
    client.prev_secret_expires = now + timedelta(seconds=stub.config.secret_grace_seconds)
    client.secret_hash = auth.digest(secret)
    return Response(
        200, {"client_secret": secret, "previous_valid_until": iso(client.prev_secret_expires)}
    )


def installations(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    client = auth.ext_client(stub, request)
    limit = int_param(request.query, "limit", 50, 1, 200)
    offset = int_param(request.query, "offset", 0, 0, 10**9)
    rows = [i for i in stub.installations.values() if i.client_id == client.id]
    items = [
        {
            "tenant_id": i.tenant_id,
            "tenant_name": stub.tenants[i.tenant_id].name,
            "installation_id": i.id,
            "key": i.key,
            "status": i.status,
            "scopes": i.granted_scopes,
            "service_account_id": i.service_account_id,
            "updated_at": iso(i.updated_at),
        }
        for i in rows[offset : offset + limit]
    ]
    return Response(200, {"items": items, "total": len(rows)})


# ---------------------------------------------------------------- 令牌端点(03 §6.3)


def token(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    client = auth.ext_client(stub, request)
    stub.limiter.check("token", client.id, 60, stub.now())
    body = json_object(request)
    grant = body.get("grant_type")
    if not isinstance(grant, str):
        raise StubError("bad_request", "缺少 grant_type")
    if grant not in ("authorization_code", "client_credentials"):
        raise StubError("oauth_unsupported_grant_type", "不支持的授权类型")
    if not stub.config.secret_key_configured:
        raise StubError("secret_key_not_configured", "主程序没有配置签名密钥")
    if grant == "client_credentials":
        return _client_credentials(stub, client, body)
    return _authorization_code(stub, client, body)


def _usable(stub: ZensStub, inst: Installation | None) -> Installation:
    if inst is None or inst.status == "revoked":
        raise StubError("extension_not_found", "该租户没有这个扩展的安装")
    client = stub.clients[inst.client_id]
    if inst.status != "active" or client.status != "active":
        raise StubError("extension_disabled", "扩展已停用")
    if stub.tenants[inst.tenant_id].status != "active":
        raise StubError("tenant_suspended", "租户已停用")
    return inst


def _client_credentials(stub: ZensStub, client: Client, body: dict[str, Any]) -> Response:
    tenant_id = body.get("tenant_id", client.tenant_id)
    if tenant_id is None or not isinstance(tenant_id, str):
        raise StubError("bad_request", "平台级登记须写 tenant_id")
    if client.tenant_id is not None and tenant_id != client.tenant_id:
        raise StubError("bad_request", "tenant_id 与登记不符")
    inst = next(
        (
            i
            for i in stub.installations.values()
            if i.client_id == client.id and i.tenant_id == tenant_id and i.status != "revoked"
        ),
        None,
    )
    inst = _usable(stub, inst)
    usable = [s for s in inst.granted_scopes if s in manifest.SA_SCOPES]
    scope = body.get("scope")
    if scope is None:
        wanted = usable
    elif isinstance(scope, str) and scope.split() and set(scope.split()) <= set(usable):
        wanted = signer.ordered(scope.split())
    else:
        raise StubError("oauth_invalid_scope", "范围超出安装批准的服务账号范围")
    access, claims = signer.sa_token(stub, inst, wanted)
    return Response(
        200,
        {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": signer.SA_LIFETIME,
            "scope": claims["scope"],
            "installation_id": inst.id,
            "service_account_id": inst.service_account_id,
        },
    )


def _authorization_code(stub: ZensStub, client: Client, body: dict[str, Any]) -> Response:
    code, redirect, verifier = body.get("code"), body.get("redirect_uri"), body.get("code_verifier")
    if not all(isinstance(v, str) for v in (code, redirect, verifier)):
        raise StubError("bad_request", "须有 code、redirect_uri、code_verifier")
    entry = stub.auth_codes.get(auth.digest(str(code)))
    now = stub.now()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(str(verifier).encode()).digest())
    ok = (
        entry is not None
        and not entry.used
        and now < entry.expires
        and entry.client_id == client.id
        and entry.redirect_uri == redirect
        and VERIFIER_RE.match(str(verifier)) is not None
        and challenge.rstrip(b"=").decode() == entry.challenge
    )
    if entry is not None:
        entry.used = True  # 一次性:无论成败都作废
    if not ok or entry is None:
        raise StubError("oauth_invalid_grant", "授权码无效")
    inst = _usable(stub, stub.installations.get(entry.installation_id))
    user = stub.tenants[inst.tenant_id].members.get(entry.user_id)
    if user is None or user.status != "active" or user.kind != "member":
        raise StubError("oauth_invalid_grant", "用户已不可用")
    access, claims = signer.user_token(stub, inst, user, "sso", entry.scope)
    return Response(
        200,
        {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": signer.SSO_LIFETIME,
            "scope": claims["scope"],
            "id_token": signer.id_token(stub, inst, user, entry.nonce),
        },
    )


# ---------------------------------------------------------------- 授权页(模拟,17 §5.1)


def authorize(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    """以控制接口设定的当前用户按 03 §6.3 判定顺序发码并 302;前三步错误不跳回。"""
    if stub.current_user is None:
        raise StubError("unauthorized", "授权页没有当前登录用户(用 /_stub/current-user 设定)")
    tenant_id, user_id = stub.current_user
    stub.limiter.check("authorize", user_id, 30, stub.now())
    q = request.query
    for key in ("client_id", "redirect_uri"):
        if not isinstance(q.get(key), str):
            raise StubError("bad_request", f"缺少 {key}")
    client = stub.clients.get(q["client_id"])
    inst = next(
        (
            i
            for i in stub.installations.values()
            if client
            and i.client_id == client.id
            and i.tenant_id == tenant_id
            and i.status == "active"
        ),
        None,
    )
    if client is None or client.status != "active" or inst is None:
        raise StubError("extension_not_found", "找不到可用的扩展")
    uris = ((client.manifest or {}).get("sso") or {}).get("redirect_uris") or []
    redirect = q["redirect_uri"]
    if redirect not in uris:
        raise StubError("redirect_uri_mismatch", "回调地址不在清单里")
    state = q.get("state", "")
    state_ok = 1 <= len(state) <= 512 and PRINTABLE.match(state) is not None
    error = _authorize_error(q, inst)
    if error is not None:
        extra = {"error": error[0], "error_description": error[1]}
        if state_ok:
            extra["state"] = state
        extra["iss"] = "zens"
        return _redirect(redirect, extra)
    code = issue_code(
        stub, inst, user_id, redirect, q["code_challenge"], q["nonce"], q["scope"].split()
    )
    return _redirect(redirect, {"code": code, "state": state, "iss": "zens"})


def _authorize_error(q: dict[str, str], inst: Installation) -> tuple[str, str] | None:
    if q.get("response_type") != "code":
        return "unsupported_response_type", "只支持 response_type=code"
    state, nonce = q.get("state", ""), q.get("nonce", "")
    if not (
        1 <= len(state) <= 512
        and PRINTABLE.match(state)
        and 1 <= len(nonce) <= 256
        and PRINTABLE.match(nonce)
        and CHALLENGE_RE.match(q.get("code_challenge", ""))
        and q.get("code_challenge_method") == "S256"
    ):
        return "invalid_request", "请求参数不完整或不合格"
    scopes = q.get("scope", "").split()
    if (
        "openid" not in scopes
        or any(s not in manifest.USER_SCOPES for s in scopes)
        or any(s not in inst.granted_scopes and s != "openid" for s in scopes)
    ):
        return "invalid_scope", "申请的范围不合格"
    if "openid" not in inst.granted_scopes:
        return "access_denied", "安装没有批准统一登录"
    return None


def _redirect(uri: str, extra: dict[str, str]) -> Response:
    parts = urlsplit(uri)
    query = parse_qsl(parts.query, keep_blank_values=True) + list(extra.items())
    target = parts._replace(query=urlencode(query)).geturl()
    return Response(302, None, {"Location": target})


# ---------------------------------------------------------------- 其余


def userinfo(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    session = auth.extension(stub, request, "openid")
    tenant, user = session.tenant, session.user
    dept = next((d for d in tenant.departments if d["id"] == user.department_id), None)
    roles = {r["key"]: r for r in tenant.roles}
    mine = [roles[k] for k in user.roles if k in roles]
    mine.sort(key=lambda r: r.get("builtin") is None)  # 先预置再业务
    body = {
        "sub": user.id,
        "tid": tenant.id,
        "tenant_name": tenant.name,
        "name": user.name,
        "email": user.email,
        "kind": user.kind,
        "identity": user.identity,
        "department": {"id": dept["id"], "name": dept["name"]} if dept else None,
        "roles": [{"key": r["key"], "name": r["name"], "builtin": r.get("builtin")} for r in mine],
        "authz_version": tenant.authz_version,
    }
    return Response(200, body)


def jwks(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    return Response(200, stub.keyring.jwks(stub.now()), {"Cache-Control": "public, max-age=3600"})


def tools_changed(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    session = auth.extension(stub, request, "agent.tools")
    inst = session.installation
    inst.catalog["fetched_at"] = None
    stub.notifications.append({"installation_id": inst.id, "at": iso(stub.now())})
    stub.defer(_refresh_later(stub, inst.id))  # 17 §5.1:记录通知并触发一次目录重拉
    return Response(204, None)


def launch_url(stub: ZensStub, installation_id: str, menu_key: str = "main") -> str:
    """用户点菜单进入扩展时,主程序打开的登录发起地址
    (03 §6.2:`iss`、`client_id`、`target_link_uri`)。"""
    inst = stub.installations[installation_id]
    man = stub.clients[inst.client_id].manifest or {}
    entry = next((m for m in man.get("menu_entries", []) if m.get("key") == menu_key), None)
    if entry is None:
        raise StubError("not_found", "菜单项不存在")
    query = {"iss": "zens", "client_id": inst.client_id, "target_link_uri": entry["url"]}
    return str(man["sso"]["initiate_login_uri"]) + "?" + urlencode(query)


ROUTES = [
    route("pair", "POST", "/api/v1/open/pair", pair, locked=False),
    route("manifest_update", "PUT", "/api/v1/open/manifest", manifest_update),
    route("secret_rotate", "POST", "/api/v1/open/client-secret/rotate", rotate_secret),
    route("installations", "GET", "/api/v1/open/installations", installations),
    route("token", "POST", "/api/v1/oauth/token", token),
    route("jwks", "GET", "/api/v1/oauth/jwks", jwks),
    route("userinfo", "GET", "/api/v1/oauth/userinfo", userinfo),
    route("authorize", "GET", "/oauth/authorize", authorize),
    route("tools_changed", "POST", "/api/v1/open/tools/changed", tools_changed),
]
