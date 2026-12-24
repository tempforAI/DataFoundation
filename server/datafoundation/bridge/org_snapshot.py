"""Consistent paginated organisation snapshots (03 §7.3, 05 §2.3)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from datafoundation.bridge.client import ZensClient
from datafoundation.bridge.paths import Endpoint
from datafoundation.bridge.service_tokens import ServiceTokenCache
from datafoundation.store import Database

PAGE_SIZE = 1000
MAX_MEMBERS = 100_000


class SnapshotError(Exception):
    def __init__(self) -> None:
        super().__init__("invalid_org_snapshot")


def _obj(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SnapshotError()
    return value


def _list(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise SnapshotError()
    return value


def _str(value: Any) -> str:
    if not isinstance(value, str):
        raise SnapshotError()
    return value


def _int(value: Any) -> int:
    if type(value) is not int:
        raise SnapshotError()
    return value


def _uuid(value: Any) -> UUID:
    text = _str(value)
    try:
        result = UUID(text)
    except ValueError:
        raise SnapshotError() from None
    if str(result) != text:
        raise SnapshotError()
    return result


def _nullable_uuid(value: Any) -> UUID | None:
    return None if value is None else _uuid(value)


def _timezone(value: Any) -> str:
    result = _str(value)
    try:
        ZoneInfo(result)
    except (ValueError, ZoneInfoNotFoundError):
        raise SnapshotError() from None
    return result


def _datetime(value: Any) -> datetime:
    try:
        parsed = datetime.fromisoformat(_str(value))
    except ValueError:
        raise SnapshotError() from None
    if parsed.tzinfo is None:
        raise SnapshotError()
    return parsed


@dataclass(frozen=True)
class Snapshot:
    version: int
    timezone: str
    generated_at: datetime
    departments: tuple[tuple[Any, ...], ...]
    roles: tuple[tuple[Any, ...], ...]
    members: tuple[tuple[Any, ...], ...]
    member_roles: tuple[tuple[UUID, str], ...]


def parse_pages(pages: list[dict[str, Any]]) -> Snapshot:
    if not pages:
        raise SnapshotError()
    head = pages[0]
    version, timezone = _int(head.get("authz_version")), _timezone(head.get("timezone"))
    generated = _datetime(head.get("generated_at"))
    if version < 0:
        raise SnapshotError()
    departments_raw, roles_raw = _list(head.get("departments")), _list(head.get("roles"))
    if len(departments_raw) > 500:
        raise SnapshotError()
    dept_ids: set[UUID] = set()
    departments: list[tuple[Any, ...]] = []
    for raw in departments_raw:
        item = _obj(raw)
        dept_id = _uuid(item.get("id"))
        if dept_id in dept_ids:
            raise SnapshotError()
        dept_ids.add(dept_id)
        if "code" not in item:
            raise SnapshotError()
        code = item["code"]
        departments.append(
            (
                dept_id,
                _nullable_uuid(item.get("parent_id")),
                _str(item.get("name")),
                "" if code is None else _str(code),
                _nullable_uuid(item.get("leader_id")),
                _int(item.get("sort")),
            )
        )
    role_keys: set[str] = set()
    external_roles: set[str] = set()
    roles: list[tuple[Any, ...]] = []
    for raw in roles_raw:
        item = _obj(raw)
        key, builtin = _str(item.get("key")), item.get("builtin")
        if (
            not key
            or key in role_keys
            or builtin not in (None, "owner", "admin", "member", "external")
            or (builtin is not None and key != builtin)
        ):
            raise SnapshotError()
        role_keys.add(key)
        # Main program exports every role, including the external builtin as
        # metadata; only owner/admin/member subjects may enter our snapshot.
        if builtin == "external":
            external_roles.add(key)
        roles.append(
            (
                key,
                _str(item.get("name")),
                builtin is not None,
                _str(item.get("description")),
                [_str(x) for x in _list(item.get("features"))],
            )
        )
    seen: set[UUID] = set()
    members: list[tuple[Any, ...]] = []
    memberships: list[tuple[UUID, str]] = []
    total = _int(_obj(head.get("members")).get("total"))
    if not 0 <= total <= MAX_MEMBERS:
        raise SnapshotError()
    for page in pages:
        if (
            _int(page.get("authz_version")) != version
            or _timezone(page.get("timezone")) != timezone
            or page.get("departments") != departments_raw
            or page.get("roles") != roles_raw
        ):
            raise SnapshotError()
        batch = _obj(page.get("members"))
        if _int(batch.get("total")) != total or _int(batch.get("offset")) != len(members):
            raise SnapshotError()
        limit = _int(batch.get("limit"))
        items = _list(batch.get("items"))
        if not 1 <= limit <= PAGE_SIZE or len(items) != min(limit, total - len(members)):
            raise SnapshotError()
        for raw in items:
            item = _obj(raw)
            member = _uuid(item.get("id"))
            dept = _nullable_uuid(item.get("department_id"))
            status, identity = item.get("status"), item.get("identity")
            if (
                member in seen
                or status not in ("active", "disabled")
                or identity not in ("owner", "admin", "member")
                or (dept is not None and dept not in dept_ids)
            ):
                raise SnapshotError()
            seen.add(member)
            members.append(
                (member, _str(item.get("name")), _str(item.get("email")), status, identity, dept)
            )
            member_roles = [_str(x) for x in _list(item.get("roles"))]
            if (
                len(set(member_roles)) != len(member_roles)
                or not set(member_roles) <= role_keys
                or not set(member_roles).isdisjoint(external_roles)
            ):
                raise SnapshotError()
            memberships.extend((member, role) for role in member_roles)
    if len(members) != total:
        raise SnapshotError()
    return Snapshot(
        version,
        timezone,
        generated,
        tuple(departments),
        tuple(roles),
        tuple(members),
        tuple(memberships),
    )


async def fetch_snapshot(client: ZensClient, credentials: ServiceTokenCache) -> Snapshot:
    """Restart boundedly if the version/timezone changes during pagination."""
    for _ in range(3):
        pages: list[dict[str, Any]] = []
        offset = 0
        while True:
            page = await client.request(
                Endpoint.ORG_SNAPSHOT,
                bearer=await credentials.get(),
                params={"limit": str(PAGE_SIZE), "offset": str(offset)},
            )
            if pages and (page.get("authz_version"), page.get("timezone")) != (
                pages[0].get("authz_version"),
                pages[0].get("timezone"),
            ):
                break
            batch = _obj(page.get("members"))
            total = _int(batch.get("total"))
            items = _list(batch.get("items"))
            if not 0 <= total <= MAX_MEMBERS or _int(batch.get("offset")) != offset:
                raise SnapshotError()
            pages.append(page)
            offset += len(items)
            if offset == total:
                return parse_pages(pages)
            if not items or offset > total or len(pages) > MAX_MEMBERS // PAGE_SIZE + 1:
                raise SnapshotError()
    raise SnapshotError()


async def publish_snapshot(db: Database, tenant: UUID, installation: UUID, value: Snapshot) -> bool:
    """Replace the complete snapshot atomically; stale writers cannot overwrite newer data."""
    async with db.in_tenant(tenant) as tx:
        current = await tx.fetchrow(
            """SELECT t.status,i.installation_id,i.status AS installation_status,
                      o.authz_version,o.generated_at
               FROM df.tenants t JOIN df.zens_installations i ON i.tenant_id=t.id
               LEFT JOIN df.org_snapshots o ON o.tenant_id=t.id
               WHERE t.id=$1 FOR UPDATE OF t,i""",
            tenant,
        )
        if (
            current is None
            or current["status"] != "active"
            or current["installation_status"] != "active"
            or current["installation_id"] != installation
        ):
            return False
        if current["authz_version"] is not None and (
            value.version < current["authz_version"]
            or (
                value.version == current["authz_version"]
                and value.generated_at < current["generated_at"]
            )
        ):
            return False
        await tx.execute("DELETE FROM df.org_member_roles WHERE tenant_id=$1", tenant)
        await tx.execute("DELETE FROM df.org_members WHERE tenant_id=$1", tenant)
        await tx.execute("DELETE FROM df.org_roles WHERE tenant_id=$1", tenant)
        await tx.execute("DELETE FROM df.org_departments WHERE tenant_id=$1", tenant)
        await tx.executemany(
            """INSERT INTO df.org_departments
               (tenant_id,id,parent_id,name,code,leader_id,sort) VALUES($1,$2,$3,$4,$5,$6,$7)""",
            [(tenant, *row) for row in value.departments],
        )
        await tx.executemany(
            """INSERT INTO df.org_roles(tenant_id,key,name,builtin,description,features)
               VALUES($1,$2,$3,$4,$5,$6)""",
            [(tenant, *row) for row in value.roles],
        )
        await tx.executemany(
            """INSERT INTO df.org_members(tenant_id,id,name,email,status,identity,department_id)
               VALUES($1,$2,$3,$4,$5,$6,$7)""",
            [(tenant, *row) for row in value.members],
        )
        await tx.executemany(
            "INSERT INTO df.org_member_roles(tenant_id,user_id,role_key) VALUES($1,$2,$3)",
            [(tenant, *row) for row in value.member_roles],
        )
        await tx.execute(
            """INSERT INTO df.org_snapshots
               (tenant_id,authz_version,timezone,generated_at,member_count,department_count,role_count)
               VALUES($1,$2,$3,$4,$5,$6,$7)
               ON CONFLICT(tenant_id) DO UPDATE SET authz_version=EXCLUDED.authz_version,
                 timezone=EXCLUDED.timezone,generated_at=EXCLUDED.generated_at,
                 member_count=EXCLUDED.member_count,department_count=EXCLUDED.department_count,
                 role_count=EXCLUDED.role_count,synced_at=clock_timestamp(),last_error_code=''""",
            tenant,
            value.version,
            value.timezone,
            value.generated_at,
            len(value.members),
            len(value.departments),
            len(value.roles),
        )
        await tx.execute(
            """UPDATE df.tenants SET org_authz_version=$2,org_synced_at=clock_timestamp()
               WHERE id=$1""",
            tenant,
            value.version,
        )
        await tx.execute(
            """UPDATE df.web_sessions SET ended_at=clock_timestamp(),
                 end_reason='member_unavailable' WHERE tenant_id=$1 AND ended_at IS NULL
                 AND NOT EXISTS(SELECT 1 FROM df.org_members m
                   WHERE m.tenant_id=$1 AND m.id=web_sessions.user_id AND m.status='active')""",
            tenant,
        )
        await tx.execute(
            """UPDATE df.zens_link SET timezone=$1,updated_at=clock_timestamp()
               WHERE id=1 AND state='paired' AND timezone<>$1""",
            value.timezone,
        )
        return True
