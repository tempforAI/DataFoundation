"""开放读接口(03 §7.3):组织快照与版本、本体、记录列表、增量变更、可见集合。

主程序的业务权限判定不实现(README「已知差异」):每个用户在每个对象上的读范围、写范围、
不可见属性由装载数据的 `visibility` 直接给出;服务账号的读写由 `service_perms` 给出。
"""

from __future__ import annotations

import base64
import copy
import json
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from tests.stubs.zens_stub import auth
from tests.stubs.zens_stub.app import route
from tests.stubs.zens_stub.http import Request, Response, StubError, int_param, json_object
from tests.stubs.zens_stub.state import (
    Member,
    ObjectType,
    Record,
    Tenant,
    Visibility,
    iso,
    member_name,
    parse_ts,
    record_title,
    stable_id,
)

if TYPE_CHECKING:
    from tests.stubs.zens_stub.app import ZensStub

WATERMARK_LAG = timedelta(seconds=60)  # 03 §7.3:水位 = 请求时刻 − 60 秒
CURSOR_VERSION = 1


# ---------------------------------------------------------------- 读范围


def visibility(tenant: Tenant, user: Member, key: str) -> Visibility:
    """用户在对象上的读范围:所有者不受限;否则取装载的 (用户, 对象),
    再退到 ("*", 对象),都没有 = 无 view。"""
    if user.kind == "service":
        perm = tenant.service_perms.get(key)
        return Visibility(view=bool(perm and perm.view), unrestricted=bool(perm and perm.view))
    if user.identity == "owner":
        return Visibility(view=True, unrestricted=True)
    return (
        tenant.visibility.get((user.id, key))
        or tenant.visibility.get(("*", key))
        or Visibility(view=False)
    )


def visible_ids(tenant: Tenant, vis: Visibility, key: str) -> set[str]:
    records = tenant.records.get(key, {})
    if not vis.view:
        return set()
    if vis.unrestricted:
        return set(records)
    return {i for i in vis.ids if i in records}


def editable_ids(tenant: Tenant, vis: Visibility, key: str) -> set[str]:
    readable = visible_ids(tenant, vis, key)
    if vis.unrestricted or vis.edit_ids is None:
        return readable
    return readable & set(vis.edit_ids)


def record_view(
    tenant: Tenant, rec: Record, hidden: list[str], with_links: bool = False
) -> dict[str, Any]:
    obj = tenant.objects.get(rec.object_type)
    data = {k: v for k, v in rec.data.items() if k not in hidden}
    view: dict[str, Any] = {
        "id": rec.id,
        "object_type": rec.object_type,
        "title": record_title(obj, rec),
        "data": data,
        "state": "",
        "state_label": "",
        "version": rec.version,
        "created_by": rec.created_by,
        "created_by_name": member_name(tenant, rec.created_by),
        "created_at": iso(rec.created_at),
        "updated_at": iso(rec.updated_at),
        "updated_by": rec.updated_by,
        "updated_by_name": member_name(tenant, rec.updated_by),
    }
    if with_links:
        view["links"] = dict(rec.links)
    return view


def _object(tenant: Tenant, key: str) -> ObjectType:
    obj = tenant.objects.get(key)
    if obj is None:
        raise StubError("object_type_not_found", f"对象 {key} 不存在")
    return obj


# ---------------------------------------------------------------- 组织


def org_snapshot(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    session = auth.extension(stub, request, "org.read")
    tenant = session.tenant
    limit = int_param(request.query, "limit", 1000, 1, 1000)
    offset = int_param(request.query, "offset", 0, 0, 10**9)
    members = [m for m in tenant.members.values() if m.kind == "member"]
    page = members[offset : offset + limit]
    body = {
        "authz_version": tenant.authz_version,
        "timezone": stub.config.timezone,
        "generated_at": iso(stub.now()),
        "departments": [
            {
                "id": d["id"],
                "parent_id": d.get("parent_id"),
                "name": d["name"],
                "code": d.get("code", ""),
                "leader_id": d.get("leader_id"),
                "sort": d.get("sort", 0),
            }
            for d in tenant.departments
        ],
        "roles": [
            {
                "key": r["key"],
                "name": r["name"],
                "builtin": r.get("builtin"),
                "description": r.get("description", ""),
                "features": list(r.get("features", [])),
            }
            for r in tenant.roles
        ],
        "members": {
            "items": [
                {
                    "id": m.id,
                    "name": m.name,
                    "email": m.email,
                    "status": m.status,
                    "identity": m.identity,
                    "department_id": m.department_id,
                    "roles": list(m.roles),
                }
                for m in page
            ],
            "total": len(members),
            "limit": limit,
            "offset": offset,
        },
    }
    return Response(200, body)


def org_version(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    session = auth.extension(stub, request, "org.read")
    return Response(
        200, {"authz_version": session.tenant.authz_version, "timezone": stub.config.timezone}
    )


# ---------------------------------------------------------------- 本体


def _manages(tenant: Tenant, user: Member) -> bool:
    return user.identity == "owner" or bool(set(user.roles) & set(tenant.ontology_manage_roles))


def crop(tenant: Tenant, user: Member, doc: dict[str, Any]) -> dict[str, Any]:
    """按调用者裁剪本体文档(03 §7.3)。文档内部键名按 README「装载格式 · 本体」的【假设】口径。"""
    out: dict[str, Any] = copy.deepcopy(doc)
    if _manages(tenant, user):
        return out
    kept: set[str] = set()
    objects = []
    for item in out.get("object_types", []):
        key = item.get("key", "")
        vis = visibility(tenant, user, key)
        if not vis.view or item.get("visibility") == "hidden":
            continue
        kept.add(key)
        item["properties"] = [
            p for p in item.get("properties", []) if p.get("key") not in vis.hidden_properties
        ]
        objects.append(item)
    out["object_types"] = objects
    out["link_types"] = [
        lt
        for lt in out.get("link_types", [])
        if lt.get("source") in kept and lt.get("target") in kept
    ]
    for name in ("terms", "metrics"):
        out[name] = [t for t in out.get(name, []) if set(t.get("objects", [])) <= kept]
    return out


def ontology(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    session = auth.extension(stub, request, "ontology.read")
    tenant = session.tenant
    at = tenant.ontology_at or stub.now()
    return Response(
        200,
        {
            "seq": tenant.ontology_seq,
            "at": iso(at),
            "doc": crop(tenant, session.user, tenant.ontology_doc),
        },
    )


def ontology_version(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    session = auth.extension(stub, request, "ontology.read")
    return Response(200, {"seq": session.tenant.ontology_seq})


# ---------------------------------------------------------------- 记录列表与增量


def records(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    session = auth.extension(stub, request, "records.read")
    tenant, key = session.tenant, params["key"]
    _object(tenant, key)
    vis = visibility(tenant, session.user, key)
    if not vis.view:
        raise StubError("object_type_not_found", f"对象 {key} 不存在")
    if request.query.get("filter"):
        raise StubError("bad_request", "桩不支持 filter(README「已知差异」)")
    limit = int_param(request.query, "limit", 50, 1, 200)
    offset = int_param(request.query, "offset", 0, 0, 10**9)
    sort = request.query.get("sort", "-created_at")
    if sort.lstrip("-") not in ("created_at", "updated_at"):
        raise StubError("bad_request", "sort 只支持 created_at、updated_at")
    q = request.query.get("q", "").strip()
    ids = visible_ids(tenant, vis, key)
    rows = [r for r in tenant.records.get(key, {}).values() if r.id in ids]
    if q:
        rows = [
            r
            for r in rows
            if q in record_title(tenant.objects.get(key), r)
            or any(q in str(v) for v in r.data.values())
        ]
    field = sort.lstrip("-")
    rows.sort(key=lambda r: (getattr(r, field), r.id), reverse=sort.startswith("-"))
    with_links = request.query.get("with_links") in ("true", "1")
    items = [
        record_view(tenant, r, vis.hidden_properties, with_links)
        for r in rows[offset : offset + limit]
    ]
    return Response(200, {"items": items, "total": len(rows)})


def _encode(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _decode(text: str) -> dict[str, Any]:
    try:
        value = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
    except (ValueError, UnicodeDecodeError) as exc:
        raise StubError("bad_request", "游标解不开") from exc
    if not isinstance(value, dict) or value.get("v") != CURSOR_VERSION:
        raise StubError("bad_request", "游标版本不对")
    return value


def changes(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    session = auth.extension(stub, request, "records.read")
    tenant, q = session.tenant, request.query
    key = q.get("object", "")
    if not key:
        raise StubError("bad_request", "缺少 object")
    _object(tenant, key)
    vis = visibility(tenant, session.user, key)
    if not vis.view:
        raise StubError("object_type_not_found", f"对象 {key} 不存在")
    if q.get("cursor") and q.get("since"):
        raise StubError("bad_request", "cursor 与 since 互斥")
    limit = int_param(q, "limit", 200, 1, 500)
    upos, dpos = _start(q, key)
    watermark = stub.now() - WATERMARK_LAG
    ids = visible_ids(tenant, vis, key)
    ups = sorted(
        (r.updated_at, r.id, r)
        for r in tenant.records.get(key, {}).values()
        if r.id in ids and (iso(r.updated_at), r.id) > upos and r.updated_at <= watermark
    )
    dels = sorted(
        (at, rid)
        for at, rid in tenant.deletes.get(key, [])
        if (iso(at), rid) > dpos and at <= watermark
    )
    merged: list[tuple[datetime, int, str, Any]] = [(t, 0, i, r) for t, i, r in ups]
    merged += [(t, 1, i, None) for t, i in dels]
    merged.sort(key=lambda x: (x[0], x[1], x[2]))
    page, more = merged[:limit], len(merged) > limit
    items: list[dict[str, Any]] = []
    for moment, kind, rid, rec in page:
        if kind == 0:
            upos = (iso(moment), rid)
            view = record_view(tenant, rec, vis.hidden_properties)
            items.append(
                {
                    "op": "upsert",
                    "id": rid,
                    "version": rec.version,
                    "updated_at": iso(moment),
                    "record": view,
                }
            )
        else:
            dpos = (iso(moment), rid)
            items.append({"op": "delete", "id": rid, "at": iso(moment)})
    if not more:
        # 读完了:两条流都推到水位,下次只取水位之后的(03 §7.3 游标编码两条流各自的位置)
        upos = max(upos, (iso(watermark), "~"))
        dpos = max(dpos, (iso(watermark), "~"))
    cursor = _encode({"v": CURSOR_VERSION, "o": key, "u": list(upos), "d": list(dpos)})
    body = {"items": items, "next_cursor": cursor, "has_more": more, "watermark": iso(watermark)}
    return Response(200, body)


def _start(q: dict[str, str], key: str) -> tuple[tuple[str, str], tuple[str, str]]:
    if q.get("cursor"):
        cur = _decode(q["cursor"])
        if cur.get("o") != key:
            raise StubError("bad_request", "游标不属于这个对象")
        u, d = cur["u"], cur["d"]
        return (str(u[0]), str(u[1])), (str(d[0]), str(d[1]))
    if q.get("since"):
        try:
            since = iso(parse_ts(q["since"]))
        except ValueError as exc:
            raise StubError("bad_request", "since 须是 RFC 3339 时刻") from exc
        return (since, ""), (since, "")
    return ("", ""), ("", "")


# ---------------------------------------------------------------- 可见集合


CHECK_KEYS = {"mode", "user_id", "object", "ids", "action"}
LIST_KEYS = {"mode", "user_id", "object", "match", "cursor", "limit"}


def authz_visible(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    session = auth.extension(stub, request, "authz.check")
    body = json_object(request, CHECK_KEYS | LIST_KEYS)
    mode = body.get("mode", "check")
    if mode not in ("check", "list"):
        raise StubError("bad_request", "mode 只能是 check 或 list")
    allowed = CHECK_KEYS if mode == "check" else LIST_KEYS
    if set(body) - allowed:
        raise StubError(
            "bad_request", f"{mode} 模式不许带 {', '.join(sorted(set(body) - allowed))}"
        )
    tenant = session.tenant
    user = _subject(session, body)
    key = body.get("object")
    if not isinstance(key, str):
        raise StubError("bad_request", "缺少 object")
    obj = _object(tenant, key)
    vis = visibility(tenant, user, key)
    if mode == "check":
        return _check(tenant, vis, key, body)
    stub.limiter.check("visible_list", session.installation.id, 300, stub.now())
    return _list(tenant, user, obj, vis, body)


def _subject(session: auth.ExtSession, body: dict[str, Any]) -> Member:
    if session.token_type == "user":  # noqa: S105 - 令牌种类,不是口令
        if "user_id" in body:
            raise StubError("bad_request", "代表令牌不许写 user_id")
        return session.user
    uid = body.get("user_id")
    if not isinstance(uid, str):
        raise StubError("bad_request", "服务账号令牌须写 user_id")
    member = session.tenant.members.get(uid)
    if member is None or member.kind != "member" or member.status != "active":
        raise StubError("not_found", "用户不存在或已停用")
    return member


def _check(tenant: Tenant, vis: Visibility, key: str, body: dict[str, Any]) -> Response:
    ids = body.get("ids")
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= 1000
        or len(set(map(str, ids))) != len(ids)
        or not all(isinstance(i, str) and auth.UUID_RE.match(i) for i in ids)
    ):
        raise StubError("bad_request", "ids 须是 1–1000 个不重复的记录 id")
    action = body.get("action", "view")
    if action not in ("view", "edit", "delete"):
        raise StubError("bad_request", "action 只能是 view、edit、delete")
    pool = visible_ids(tenant, vis, key) if action == "view" else editable_ids(tenant, vis, key)
    return Response(
        200,
        {
            "mode": "check",
            "authz_version": tenant.authz_version,
            "visible": [i for i in ids if i in pool],
        },
    )


def _list(
    tenant: Tenant, user: Member, obj: ObjectType, vis: Visibility, body: dict[str, Any]
) -> Response:
    match = body.get("match", "record_id")
    if match not in ("record_id", "identity"):
        raise StubError("bad_request", "match 只能是 record_id 或 identity")
    limit = body.get("limit", 5000)
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 5000:
        raise StubError("bad_request", "limit 须在 1–5000 之间")
    if match == "identity" and (not obj.identity or obj.identity_paused):
        raise StubError(
            "validation_failed",
            "对象没有可用的识别方式",
            [{"field": "match", "message": "识别方式未设置或已暂停"}],
        )
    offset = 0
    if body.get("cursor") is not None:
        cur = _decode(str(body["cursor"]))
        if (cur.get("u"), cur.get("o"), cur.get("m")) != (user.id, obj.key, match):
            raise StubError("bad_request", "游标与本次请求不一致")
        offset = int(cur.get("p", 0))
    head = {
        "mode": "list",
        "object": obj.key,
        "match": match,
        "authz_version": tenant.authz_version,
    }
    if vis.view and vis.unrestricted:
        return Response(
            200,
            {
                **head,
                "unrestricted": True,
                "hidden_properties": [],
                "items": [],
                "next_cursor": None,
            },
        )
    if not vis.view:
        return Response(
            200,
            {
                **head,
                "unrestricted": False,
                "hidden_properties": [],
                "items": [],
                "next_cursor": None,
            },
        )
    items = _list_items(tenant, obj, vis, match)
    page = items[offset : offset + limit]
    nxt = None
    if offset + limit < len(items):
        nxt = _encode(
            {"v": CURSOR_VERSION, "u": user.id, "o": obj.key, "m": match, "p": offset + limit}
        )
    hidden = list(vis.hidden_properties)
    return Response(
        200,
        {
            **head,
            "unrestricted": False,
            "hidden_properties": hidden,
            "items": page,
            "next_cursor": nxt,
        },
    )


def _list_items(tenant: Tenant, obj: ObjectType, vis: Visibility, match: str) -> list[Any]:
    ids = visible_ids(tenant, vis, obj.key)
    rows = sorted(
        (r for r in tenant.records.get(obj.key, {}).values() if r.id in ids),
        key=lambda r: (r.created_at, r.id),
        reverse=True,
    )
    if match == "record_id":
        out: list[Any] = [r.id for r in rows]
        # 故障注入:另外编造 N 个可见编号(07:E-93 的 20001 个),确定性生成
        out += [stable_id("synthetic", obj.key, str(i)) for i in range(vis.synthetic_count)]
        return out
    values = []
    for r in rows:
        parts = [normalize(r.data.get(p)) for p in obj.identity]
        if all(parts):
            values.append(parts)
    return values


def normalize(value: Any) -> str:
    """识别键归一化(主程序契约§4.5.1 的桩内口径):字符串去首尾空白,数字按数值取文本,空 → ""。"""
    if value is None or isinstance(value, (dict, list)):
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (int, float)):
        return str(value)
    return str(value).strip()


ROUTES = [
    route("org_snapshot", "GET", "/api/v1/open/org/snapshot", org_snapshot),
    route("org_version", "GET", "/api/v1/open/org/version", org_version),
    route("ontology", "GET", "/api/v1/open/ontology", ontology),
    route("ontology_version", "GET", "/api/v1/open/ontology/version", ontology_version),
    route("records", "GET", "/api/v1/open/object-types/{key}/records", records),
    route("changes", "GET", "/api/v1/open/records/changes", changes),
    route("authz_visible", "POST", "/api/v1/open/authz/visible", authz_visible),
]
