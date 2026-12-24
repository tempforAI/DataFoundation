"""按识别键写入记录(03 §8.3):每批 ≤ 500、逐条结果、`dry_run`、识别键归一化。

逐条判定按 §8.3 的步 1–4;桩只校验《03》对外可见的部分:字段权限(`service_perms.forbidden_fields`)、
属性存在、关联写法与对端存在、唯一属性查重。主程序的流程规则、公式字段、必选关联等不实现(README「已知差异」)。
`dry_run` 在一份工作副本上照做后丢弃。
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

from tests.stubs.zens_stub import auth
from tests.stubs.zens_stub.app import route
from tests.stubs.zens_stub.http import Request, Response, StubError, json_object
from tests.stubs.zens_stub.openread import normalize
from tests.stubs.zens_stub.state import ObjectType, Record, ServicePerm, Tenant

if TYPE_CHECKING:
    from tests.stubs.zens_stub.app import ZensStub

MAX_ITEMS = 500


class ItemError(Exception):
    def __init__(self, code: str, message: str, details: Any = None) -> None:
        super().__init__(code)
        self.code, self.message, self.details = code, message, details

    def view(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details is not None:
            out["details"] = self.details
        return out


def _shape(body: dict[str, Any]) -> list[dict[str, Any]]:
    """请求体形态:未知键(含条目与关联里的)→ 400 bad_request。"""
    items = body.get("items")
    if not isinstance(items, list):
        raise StubError("bad_request", "items 须是数组")
    if "dry_run" in body and not isinstance(body["dry_run"], bool):
        raise StubError("bad_request", "dry_run 须是布尔")
    for item in items:
        if (
            not isinstance(item, dict)
            or set(item) - {"data", "links"}
            or not isinstance(item.get("data"), dict)
        ):
            raise StubError("bad_request", "条目须是 {data, links?}")
        for link in item.get("links", []) or []:
            forms = [k for k in ("target", "target_unique", "clear") if k in (link or {})]
            if (
                not isinstance(link, dict)
                or set(link) - {"link", "target", "target_unique", "clear"}
                or len(forms) != 1
            ):
                raise StubError("bad_request", "关联须恰好是一种写法")
            tu = link.get("target_unique")
            if tu is not None and (not isinstance(tu, dict) or set(tu) != {"property", "value"}):
                raise StubError("bad_request", "target_unique 须是 {property, value}")
    return items


def _has_nul(value: Any) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, dict):
        return any(_has_nul(k) or _has_nul(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_has_nul(v) for v in value)
    return False


def upsert(stub: ZensStub, request: Request, params: dict[str, str]) -> Response:
    session = auth.extension(stub, request, "records.write")
    stub.limiter.check("upsert", session.installation.id, 60, stub.now())
    body = json_object(request, {"match", "items", "dry_run"})
    items = _shape(body)
    tenant, key = session.tenant, params["key"]
    obj = tenant.objects.get(key)
    perm = tenant.service_perms.get(key) or ServicePerm(view=False)
    if obj is None or not perm.view:
        raise StubError("object_type_not_found", f"对象 {key} 不存在")
    match = body.get("match", "$identity")
    parts = _match_parts(obj, match)
    if not 1 <= len(items) <= MAX_ITEMS:
        raise StubError(
            "validation_failed", "items 数量越界", [{"field": "items", "message": "1–500 项"}]
        )
    if _has_nul(body):
        raise StubError(
            "validation_failed", "请求体含空字符", [{"field": "items", "message": "含 U+0000"}]
        )
    work = {k: {i: copy.deepcopy(r) for i, r in rows.items()} for k, rows in tenant.records.items()}
    ctx = _Ctx(stub, tenant, obj, perm, work, session.user.id, parts)
    results, summary = [], {"created": 0, "updated": 0, "unchanged": 0, "failed": 0}
    for index, item in enumerate(items):
        try:
            status, rec = ctx.apply(item)
            results.append({"index": index, "status": status, "id": rec.id, "version": rec.version})
            summary[status] += 1
        except ItemError as err:
            results.append({"index": index, "status": "failed", "error": err.view()})
            summary["failed"] += 1
    if not body.get("dry_run", False):
        tenant.records.clear()
        tenant.records.update(work)
    return Response(200, {"summary": summary, "results": results})


def _match_parts(obj: ObjectType, match: Any) -> list[str]:
    bad = StubError(
        "validation_failed",
        "match 不合格",
        [{"field": "match", "message": "识别方式或唯一属性不可用"}],
    )
    if match == "$identity":
        if not obj.identity or obj.identity_paused:
            raise bad
        return list(obj.identity)
    if isinstance(match, str) and match in obj.unique and match not in obj.paused_unique:
        return [match]
    raise bad


class _Ctx:
    def __init__(
        self,
        stub: ZensStub,
        tenant: Tenant,
        obj: ObjectType,
        perm: ServicePerm,
        work: dict[str, dict[str, Record]],
        actor: str,
        parts: list[str],
    ) -> None:
        self.stub, self.tenant, self.obj, self.perm = stub, tenant, obj, perm
        self.work, self.actor, self.parts = work, actor, parts

    def _find(self, values: list[str]) -> Record | None:
        for rec in self.work.setdefault(self.obj.key, {}).values():
            if [normalize(rec.data.get(p)) for p in self.parts] == values:
                return rec
        return None

    def apply(self, item: dict[str, Any]) -> tuple[str, Record]:
        data = item["data"]
        values = [normalize(data.get(p)) for p in self.parts]
        if not all(values):
            raise ItemError("match_key_missing", "缺少识别键的值")
        found = self._find(values)
        unknown = [k for k in data if k not in self.obj.properties]
        if unknown:
            raise ItemError(
                "validation_failed",
                "属性不存在",
                [{"field": k, "message": "未知属性"} for k in unknown],
            )
        links = self._links(item.get("links") or [], creating=found is None)
        if found is None:
            return "created", self._create(data, links)
        return self._update(found, data, links)

    def _links(self, raw: list[dict[str, Any]], creating: bool) -> dict[str, str | None]:
        out: dict[str, str | None] = {}
        for link in raw:
            spec = self.obj.links.get(link.get("link", ""))
            if spec is None:
                raise ItemError(
                    "link_endpoint_invalid", f"关联 {link.get('link')} 不是本对象的单值一端"
                )
            if link.get("clear"):
                if not creating:
                    out[link["link"]] = None
                continue
            target_obj = spec["target"]
            rows = self.work.get(target_obj, {})
            if "target" in link:
                target = link["target"] if link["target"] in rows else None
            else:
                tu = link["target_unique"]
                tobj = self.tenant.objects.get(target_obj)
                if tobj is None or tu["property"] not in tobj.unique:
                    raise ItemError("link_endpoint_invalid", "target_unique 的属性不是唯一属性")
                want = normalize(tu["value"])
                target = next(
                    (r.id for r in rows.values() if normalize(r.data.get(tu["property"])) == want),
                    None,
                )
            if target is None:
                raise ItemError("link_target_not_found", "关联的对端记录不存在")
            out[link["link"]] = target
        return out

    def _forbidden(self, data: dict[str, Any], current: dict[str, Any] | None) -> None:
        for name in self.perm.forbidden_fields:
            if name in data and (current is None or current.get(name) != data[name]):
                raise ItemError("field_forbidden", f"不能写字段 {name}")

    def _version(self, old: int = 0) -> int:
        return max(old + 1, int(self.stub.now().timestamp() * 1000))

    def _create(self, data: dict[str, Any], links: dict[str, str | None]) -> Record:
        if not self.perm.create:
            raise ItemError("permission_denied", "服务账号不能新建这个对象的记录")
        self._forbidden(data, None)
        self._unique(data, None)
        now = self.stub.now()
        rec = Record(
            id=auth.new_id(),
            object_type=self.obj.key,
            data=copy.deepcopy(data),
            created_by=self.actor,
            created_at=now,
            updated_at=now,
            version=self._version(),
            links={k: v for k, v in links.items() if v is not None},
        )
        self.work[self.obj.key][rec.id] = rec
        return rec

    def _update(
        self, rec: Record, data: dict[str, Any], links: dict[str, str | None]
    ) -> tuple[str, Record]:
        if not self.perm.edit:
            raise ItemError("permission_denied", "服务账号不能编辑这个对象的记录")
        self._forbidden(data, rec.data)
        merged = {**rec.data, **data}
        new_links = dict(rec.links)
        for name, target in links.items():
            if target is None:
                new_links.pop(name, None)
            else:
                new_links[name] = target
        if merged == rec.data and new_links == rec.links:
            return "unchanged", rec
        self._unique(merged, rec.id)
        rec.data, rec.links = merged, new_links
        rec.updated_at, rec.updated_by = self.stub.now(), self.actor
        rec.version = self._version(rec.version)
        return "updated", rec

    def _unique(self, data: dict[str, Any], own: str | None) -> None:
        for name in self.obj.unique:
            value = normalize(data.get(name))
            if not value:
                continue
            for other in self.work[self.obj.key].values():
                if other.id != own and normalize(other.data.get(name)) == value:
                    raise ItemError(
                        "validation_failed", "唯一属性重复", [{"field": name, "message": "已存在"}]
                    )


ROUTES = [route("upsert", "POST", "/api/v1/open/object-types/{key}/records/upsert", upsert)]
