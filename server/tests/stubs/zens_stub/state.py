"""样例主程序桩的内存状态与装载格式(17 §5.1「测试控制接口 · 装载数据」)。

只按《03》对外可见的形状建模,不模仿主程序内部表结构(17 §5.1 保真第 2 条):组织(部门、角色、成员)、
本体文档与对象、记录(含删除流水)、每个用户在每个对象上的可见集合、扩展登记与安装、授权码、变更单。

装载格式(`load_seed` 的入参,也是 `/_stub/load` 的请求体)见 README「装载格式」;主程序的业务权限判定
不实现,可见集合与不可见属性由装载数据直接给出(README「已知差异」)。
"""

from __future__ import annotations

import copy
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

NAMESPACE = uuid.UUID("6f1c2d3e-4b5a-4c6d-8e7f-0a1b2c3d4e5f")


def stable_id(*parts: str) -> str:
    """装载数据里用名字指代实体时,换成确定的 UUID(同名同 id,便于用例互相引用)。"""
    return str(uuid.uuid5(NAMESPACE, "/".join(parts)))


def iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def parse_ts(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


@dataclass
class Member:
    id: str
    tenant_id: str
    name: str
    email: str = ""
    status: str = "active"  # active | disabled
    identity: str = "member"  # owner | admin | member
    department_id: str | None = None
    roles: list[str] = field(default_factory=list)
    kind: str = "member"  # member | service
    password_changed_at: datetime | None = None


@dataclass
class ObjectType:
    key: str
    properties: list[str]
    identity: list[str] = field(default_factory=list)
    identity_paused: bool = False
    unique: list[str] = field(default_factory=list)
    paused_unique: list[str] = field(default_factory=list)
    title_property: str = "name"
    links: dict[str, dict[str, Any]] = field(default_factory=dict)  # link → {"target": 对象}


@dataclass
class Record:
    id: str
    object_type: str
    data: dict[str, Any]
    created_by: str
    created_at: datetime
    updated_at: datetime
    version: int
    updated_by: str | None = None
    links: dict[str, str | None] = field(default_factory=dict)


@dataclass
class Visibility:
    """某用户在某对象上的读范围(主程序业务判定的结果,由装载数据给出)。"""

    view: bool = True
    unrestricted: bool = False
    ids: list[str] = field(default_factory=list)
    hidden_properties: list[str] = field(default_factory=list)
    edit_ids: list[str] | None = None  # None = 与 ids 相同
    synthetic_count: int = 0  # 故障注入:另外编造 N 个可见编号(07:E-93 的 20001 个)


@dataclass
class ServicePerm:
    view: bool = True
    create: bool = True
    edit: bool = True
    forbidden_fields: list[str] = field(default_factory=list)


@dataclass
class Tenant:
    id: str
    name: str
    status: str = "active"  # active | suspended
    authz_version: int = 1
    departments: list[dict[str, Any]] = field(default_factory=list)
    roles: list[dict[str, Any]] = field(default_factory=list)
    members: dict[str, Member] = field(default_factory=dict)
    ontology_seq: int = 0
    ontology_at: datetime | None = None
    ontology_doc: dict[str, Any] = field(default_factory=dict)
    ontology_manage_roles: list[str] = field(default_factory=list)
    objects: dict[str, ObjectType] = field(default_factory=dict)
    records: dict[str, dict[str, Record]] = field(default_factory=dict)
    deletes: dict[str, list[tuple[datetime, str]]] = field(default_factory=dict)
    visibility: dict[tuple[str, str], Visibility] = field(default_factory=dict)
    service_perms: dict[str, ServicePerm] = field(default_factory=dict)

    def bump(self) -> None:
        self.authz_version += 1


@dataclass
class Client:
    """扩展登记(`ext_clients` 一行的对外可见部分,03 §4.4)。"""

    id: str
    tenant_id: str | None
    name: str
    status: str  # pairing | active | disabled | incompatible | revoked
    allowed_scopes: list[str]
    private_network: bool
    created_at: datetime
    pairing_hash: str | None = None
    pairing_expires: datetime | None = None
    replace_installation_id: str | None = None
    manifest: dict[str, Any] | None = None
    protocol_version: str | None = None
    secret_hash: str | None = None
    prev_secret_hash: str | None = None
    prev_secret_expires: datetime | None = None
    paired_at: datetime | None = None


@dataclass
class Installation:
    id: str
    tenant_id: str
    client_id: str
    key: str
    status: str  # active | disabled | revoked
    granted_scopes: list[str]
    service_account_id: str
    updated_at: datetime
    catalog: dict[str, Any] = field(default_factory=dict)
    initialized_at: datetime | None = None


@dataclass
class AuthCode:
    code_hash: str
    client_id: str
    installation_id: str
    tenant_id: str
    user_id: str
    redirect_uri: str
    challenge: str
    nonce: str
    scope: list[str]
    expires: datetime
    used: bool = False


@dataclass
class Proposal:
    """外部动作变更单(03 §9.5)在桩里的最小形状。"""

    id: str
    installation_id: str
    tenant_id: str
    user_id: str
    tool: str
    ref: str
    preview: dict[str, Any]
    expires_at: datetime
    status: str = "pending"  # pending | executing | executed | failed | cancelled | expired
    result: dict[str, Any] | None = None
    error_message: str = ""
    last_token: str = ""


# ---------------------------------------------------------------- 装载


def _member(tenant_id: str, raw: dict[str, Any]) -> Member:
    return Member(
        id=raw["id"],
        tenant_id=tenant_id,
        name=raw["name"],
        email=raw.get("email", ""),
        status=raw.get("status", "active"),
        identity=raw.get("identity", "member"),
        department_id=raw.get("department_id"),
        roles=list(raw.get("roles", [])),
        kind=raw.get("kind", "member"),
        password_changed_at=parse_ts(raw["password_changed_at"])
        if raw.get("password_changed_at")
        else None,
    )


def _object(key: str, raw: dict[str, Any]) -> ObjectType:
    return ObjectType(
        key=key,
        properties=list(raw.get("properties", [])),
        identity=list(raw.get("identity", [])),
        identity_paused=bool(raw.get("identity_paused", False)),
        unique=list(raw.get("unique", [])),
        paused_unique=list(raw.get("paused_unique", [])),
        title_property=raw.get("title_property", "name"),
        links=copy.deepcopy(raw.get("links", {})),
    )


def _record(key: str, raw: dict[str, Any], now: datetime) -> Record:
    created = parse_ts(raw["created_at"]) if raw.get("created_at") else now
    updated = parse_ts(raw["updated_at"]) if raw.get("updated_at") else created
    return Record(
        id=raw["id"],
        object_type=key,
        data=copy.deepcopy(raw.get("data", {})),
        created_by=raw["created_by"],
        created_at=created,
        updated_at=updated,
        version=int(raw.get("version", int(updated.timestamp() * 1000))),
        updated_by=raw.get("updated_by"),
        links=dict(raw.get("links", {})),
    )


def _visibility(raw: dict[str, Any]) -> Visibility:
    return Visibility(
        view=bool(raw.get("view", True)),
        unrestricted=bool(raw.get("unrestricted", False)),
        ids=list(raw.get("ids", [])),
        hidden_properties=list(raw.get("hidden_properties", [])),
        edit_ids=list(raw["edit_ids"]) if raw.get("edit_ids") is not None else None,
        synthetic_count=int(raw.get("synthetic_count", 0)),
    )


def load_tenant(raw: dict[str, Any], now: datetime) -> Tenant:
    tenant = Tenant(
        id=raw["id"],
        name=raw["name"],
        status=raw.get("status", "active"),
        authz_version=int(raw.get("authz_version", 1)),
        departments=copy.deepcopy(raw.get("departments", [])),
        roles=copy.deepcopy(raw.get("roles", [])),
        ontology_manage_roles=list(raw.get("ontology_manage_roles", [])),
    )
    for m in raw.get("members", []):
        tenant.members[m["id"]] = _member(tenant.id, m)
    onto = raw.get("ontology", {})
    tenant.ontology_seq = int(onto.get("seq", 0))
    tenant.ontology_at = parse_ts(onto["at"]) if onto.get("at") else None
    tenant.ontology_doc = copy.deepcopy(onto.get("doc", empty_doc()))
    for key, obj in raw.get("objects", {}).items():
        tenant.objects[key] = _object(key, obj)
        tenant.records.setdefault(key, {})
        tenant.deletes.setdefault(key, [])
    for key, rows in raw.get("records", {}).items():
        bucket = tenant.records.setdefault(key, {})
        for row in rows:
            rec = _record(key, row, now)
            bucket[rec.id] = rec
    for key, rows in raw.get("deletes", {}).items():
        tenant.deletes.setdefault(key, []).extend((parse_ts(r["at"]), r["id"]) for r in rows)
    for user_id, per_object in raw.get("visibility", {}).items():
        for key, vis in per_object.items():
            tenant.visibility[(user_id, key)] = _visibility(vis)
    for key, perm in raw.get("service_perms", {}).items():
        tenant.service_perms[key] = ServicePerm(
            view=bool(perm.get("view", True)),
            create=bool(perm.get("create", True)),
            edit=bool(perm.get("edit", True)),
            forbidden_fields=list(perm.get("forbidden_fields", [])),
        )
    return tenant


def extend_tenant(tenant: Tenant, raw: dict[str, Any], now: datetime) -> None:
    """在已装载的租户上追加对象、记录与可见集合(数据生成器 `--load stub` 产出的装载块用它)。"""
    for key, obj in raw.get("objects", {}).items():
        tenant.objects[key] = _object(key, obj)
        tenant.records.setdefault(key, {})
        tenant.deletes.setdefault(key, [])
    for key, rows in raw.get("records", {}).items():
        bucket = tenant.records.setdefault(key, {})
        for row in rows:
            rec = _record(key, row, now)
            bucket[rec.id] = rec
    for user_id, per_object in raw.get("visibility", {}).items():
        for key, vis in per_object.items():
            tenant.visibility[(user_id, key)] = _visibility(vis)
    for key, perm in raw.get("service_perms", {}).items():
        tenant.service_perms[key] = ServicePerm(**perm)
    if raw.get("ontology_doc") is not None:
        tenant.ontology_doc = copy.deepcopy(raw["ontology_doc"])
        tenant.ontology_seq = int(raw.get("ontology_seq", tenant.ontology_seq + 1))
        tenant.ontology_at = now
    tenant.bump()


def empty_doc() -> dict[str, Any]:
    """本体文档 `format: 1` 的空壳(主程序契约§4.9.1 的顶层键)。"""
    return {
        "format": 1,
        "groups": [],
        "object_types": [],
        "link_types": [],
        "terms": [],
        "metrics": [],
    }


def record_title(obj: ObjectType | None, rec: Record) -> str:
    if obj is not None and obj.title_property in rec.data:
        return str(rec.data[obj.title_property])
    for key in ("name", "title", "code"):
        if key in rec.data:
            return str(rec.data[key])
    return rec.id


def member_name(tenant: Tenant, user_id: str | None) -> str:
    if user_id is None:
        return "系统"
    member = tenant.members.get(user_id)
    return member.name if member else "系统"
