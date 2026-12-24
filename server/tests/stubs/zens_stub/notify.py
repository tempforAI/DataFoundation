"""站内通知投递(03 §11.3,期三):`POST /api/v1/open/notifications`。

扩展以服务账号令牌(范围 `notify.send`)投一条通知,桩把收件人规则解析成本租户启用中的成员,逐人写一条
`kind = extension` 的站内通知;`source_key = ext:<安装 id>:<去重键>`,`(source_key, 收件人)` 唯一,
同一去重键重投只计 `duplicates` 不重写(03 §11.2)。写下的通知存进 `stub.inbox`,控制接口
`GET /_stub/inbox` 可查(给订阅投递一类的联调用例断言)。

桩只做《03》对外可见的部分:请求形状(拒绝未知键 → 400)、字段规则(→ 422 `validation_failed`,
`details` 逐字段)、收件人解析与去重、每安装每分钟 60 次限流。
收件箱读取(主程序契约§7.7.2 的 `app` 键)、`ext_access_log` 留痕不在桩里(README「已知差异」)。
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from tests.stubs.zens_stub import auth
from tests.stubs.zens_stub.app import route
from tests.stubs.zens_stub.http import Request, Response, StubError, json_object
from tests.stubs.zens_stub.state import Tenant, iso

if TYPE_CHECKING:
    from tests.stubs.zens_stub.app import ZensStub

FIELDS = {"recipients", "title", "body", "entry", "path", "dedupe_key"}
RECIPIENT_KEYS = {"user_ids", "roles", "departments"}
LIMITS = {"user_ids": 500, "roles": 20, "departments": 20}  # 03 §11.3 recipients 行
MAX_RECIPIENTS = 500
DEDUPE_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
PER_MINUTE = 60  # 每安装每分钟;另计入 auth.extension 里的 600 次总额(03 §11.3、§2.7)


def _shape(body: dict[str, Any]) -> dict[str, list[str]]:
    """类型与未知键 → 400 bad_request(03 §11.3「拒绝未知键」);取值越界留给 _rules 报 422。"""
    rec = body.get("recipients")
    if not isinstance(rec, dict) or set(rec) - RECIPIENT_KEYS:
        raise StubError("bad_request", "recipients 须是 {user_ids?, roles?, departments?}")
    for key, value in rec.items():
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise StubError("bad_request", f"recipients.{key} 须是字符串数组")
    for key in ("title", "dedupe_key"):
        if not isinstance(body.get(key), str):
            raise StubError("bad_request", f"{key} 须是字符串")
    for key in ("body", "entry", "path"):
        if key in body and not isinstance(body[key], str):
            raise StubError("bad_request", f"{key} 须是字符串")
    return {k: list(v) for k, v in rec.items()}


def _rules(body: dict[str, Any], rec: dict[str, list[str]], entries: set[str]) -> None:
    """字段规则(03 §11.3 表):一次给出全部不合格字段。"""
    bad: list[dict[str, str]] = []

    def fail(field: str, message: str) -> None:
        bad.append({"field": field, "message": message})

    if not any(rec.get(k) for k in RECIPIENT_KEYS):
        fail("recipients", "user_ids、roles、departments 至少一项非空")
    for key, limit in LIMITS.items():
        if len(rec.get(key, [])) > limit:
            fail("recipients", f"{key} 不能超过 {limit} 项")
    if not 1 <= len(body["title"].strip()) <= 100:
        fail("title", "去首尾空白后 1–100 字")
    if len(body.get("body", "")) > 1000:
        fail("body", "不能超过 1000 字")
    if "entry" in body and body["entry"] not in entries:
        fail("entry", "清单里没有这个入口")
    path = body.get("path")
    if path is not None and "entry" not in body:
        fail("path", "有 path 须同时有 entry")
    elif path is not None and (not path.startswith("/") or len(path) > 500):
        fail("path", "须以 / 开头且不超过 500 字")
    if not DEDUPE_RE.fullmatch(body["dedupe_key"]):
        fail("dedupe_key", "1–128 字符,只许字母、数字与 . _ : -")
    if bad:
        raise StubError("validation_failed", "通知不合格", bad)


def _departments(tenant: Tenant, roots: list[str]) -> set[str]:
    """含下级部门(03 §11.3「departments 含下级」)。"""
    found = set(roots)
    grew = True
    while grew:
        grew = False
        for dept in tenant.departments:
            if dept.get("parent_id") in found and dept["id"] not in found:
                found.add(dept["id"])
                grew = True
    return found


def resolve(tenant: Tenant, rec: dict[str, list[str]]) -> list[str]:
    """三种规则合并去重,只留启用中的成员;服务账号不收(03 §11.8)。顺序按成员 id,结果稳定。"""
    users, roles = set(rec.get("user_ids", [])), set(rec.get("roles", []))
    depts = _departments(tenant, rec.get("departments", []))
    out = []
    for member in tenant.members.values():
        if member.kind != "member" or member.status != "active":
            continue
        if member.id in users or roles & set(member.roles) or member.department_id in depts:
            out.append(member.id)
    return sorted(out)


def _entries(manifest: dict[str, Any]) -> set[str]:
    entries = manifest.get("menu_entries")
    if not isinstance(entries, list):
        return set()
    return {e["key"] for e in entries if isinstance(e, dict) and isinstance(e.get("key"), str)}


def send(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    session = auth.extension(stub, request, "notify.send")
    stub.limiter.check("notify", session.installation.id, PER_MINUTE, stub.now())
    body = json_object(request, FIELDS)
    rec = _shape(body)
    _rules(body, rec, _entries(session.client.manifest or {}))
    recipients = resolve(session.tenant, rec)
    if len(recipients) > MAX_RECIPIENTS:
        raise StubError(
            "validation_failed",
            "收件人太多",
            [{"field": "recipients", "message": f"合并后超过 {MAX_RECIPIENTS} 人"}],
        )
    source = f"ext:{session.installation.id}:{body['dedupe_key']}"
    seen = {(n["source_key"], n["user_id"]) for n in stub.inbox}
    accepted = duplicates = 0
    for user_id in recipients:
        if (source, user_id) in seen:
            duplicates += 1
            continue
        accepted += 1
        stub.inbox.append(
            {
                "tenant_id": session.tenant.id,
                "user_id": user_id,
                "kind": "extension",
                "source_key": source,
                "installation_id": session.installation.id,
                "title": body["title"].strip(),
                "body": body.get("body", ""),
                "entry": body.get("entry"),
                "path": body.get("path"),
                "at": iso(stub.now()),
            }
        )
    return Response(202, {"accepted": accepted, "duplicates": duplicates})


ROUTES = [route("notifications", "POST", "/api/v1/open/notifications", send)]
