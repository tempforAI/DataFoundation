"""当前主体解析骨架(07 §2.1–§2.2、§3.3;12 §1.5;05 §1.5 `resolve_session`)。

会话 Cookie 里是 256 位随机串,库里只存其 SHA-256(15 §4.3)。解析分两步:
1. 平台事务里调特权函数 `df.resolve_session(hash)` 得到租户与会话(只返回未结束、未过期的会话);
2. 在该租户事务里读会话、租户状态、组织快照里的成员与角色、功能点授予,按 07 §3.3 展开功能点。

成员不在组织快照或已停用 → 视同未登录(401);租户已停用 → `TenantSuspended`(403,判定顺序在
CSRF 之后,由 `api.routes` 决定何时抛出)。会话续期、成员状态按已载入的组织快照每请求核对。
组织快照刷新、CSRF Cookie 补发归统一登录
(P1-06)。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from datafoundation.store import Database
from datafoundation.tenancy.features import expand_features


class Unauthenticated(Exception):
    """无会话、会话无效或过期、主体不在组织快照或已停用(12 §5.1 `unauthorized`)。"""


@dataclass(frozen=True)
class Department:
    id: UUID
    name: str


@dataclass(frozen=True)
class Principal:
    tenant_id: UUID
    tenant_name: str
    tenant_status: str  # active / suspended
    session_id: UUID
    user_id: UUID
    name: str
    email: str
    identity: str  # owner / admin / member
    roles: frozenset[str]
    features: frozenset[str]
    department: Department | None
    session_expires_at: datetime

    @property
    def tenant_suspended(self) -> bool:
        return self.tenant_status != "active"

    def has(self, feature: str) -> bool:
        return feature in self.features


def session_token_hash(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


async def resolve_session(db: Database, token: str) -> Principal:
    if not token or len(token) > 256:
        raise Unauthenticated
    async with db.platform() as tx:
        found = await tx.fetchrow(
            "SELECT tenant_id, session_id FROM df.resolve_session($1)", session_token_hash(token)
        )
    if found is None:
        raise Unauthenticated
    tenant_id: UUID = found["tenant_id"]
    async with db.in_tenant(tenant_id) as tx:
        session = await tx.fetchrow(
            """SELECT s.user_id, s.absolute_expires_at, t.name AS tenant_name, t.status,
                       LEAST(t.org_synced_at,o.synced_at,i.synced_at) AS trusted_at
                 FROM df.web_sessions AS s JOIN df.tenants AS t ON t.id = s.tenant_id
                 JOIN df.org_snapshots AS o ON o.tenant_id=t.id
                 JOIN df.zens_installations AS i ON i.tenant_id=t.id
                WHERE s.id = $1 AND s.ended_at IS NULL
                  AND s.idle_expires_at > clock_timestamp()
                  AND s.absolute_expires_at > clock_timestamp()
                  AND i.status='active'
                  AND EXISTS(SELECT 1 FROM df.zens_link WHERE id=1 AND state='paired')
                  AND t.org_synced_at>clock_timestamp()-interval '15 minutes'
                  AND o.synced_at>clock_timestamp()-interval '15 minutes'
                  AND i.synced_at>clock_timestamp()-interval '15 minutes'
                FOR UPDATE OF s""",
            found["session_id"],
        )
        if session is None:
            raise Unauthenticated
        member = await tx.fetchrow(
            """SELECT m.name, m.email, m.status, m.identity, m.department_id, d.name AS dept_name
                 FROM df.org_members AS m
                 LEFT JOIN df.org_departments AS d
                   ON d.tenant_id = m.tenant_id AND d.id = m.department_id
                WHERE m.id = $1""",
            session["user_id"],
        )
        if member is None or member["status"] != "active":
            # Commit the revocation before returning unauthenticated to the caller.
            await tx.execute(
                """UPDATE df.web_sessions SET ended_at=clock_timestamp(),
                         end_reason='member_unavailable' WHERE id=$1""",
                found["session_id"],
            )
            role_rows, grant_rows = [], []
        else:
            if session["status"] == "active":
                await tx.execute(
                    """WITH n AS (SELECT clock_timestamp() AS t)
                       UPDATE df.web_sessions SET last_seen_at=n.t,member_checked_at=$2,
                         idle_expires_at=LEAST(absolute_expires_at,n.t+interval '30 minutes')
                       FROM n WHERE id=$1""",
                    found["session_id"],
                    session["trusted_at"],
                )
            role_rows = await tx.fetch(
                "SELECT role_key FROM df.org_member_roles WHERE user_id = $1", session["user_id"]
            )
            grant_rows = await tx.fetch("SELECT role_key, features FROM df.feature_grants")
    if member is None or member["status"] != "active":
        raise Unauthenticated
    identity = str(member["identity"])
    # 预置角色 admin / member 与账号身份同名;快照里没有显式角色行时按身份补上【假设,见进度日志】。
    roles = {str(r["role_key"]) for r in role_rows}
    if identity in ("admin", "member"):
        roles.add(identity)
    granted = {f for r in grant_rows if r["role_key"] in roles for f in r["features"]}
    tenant_granted = {f for r in grant_rows for f in r["features"]}
    department = (
        Department(member["department_id"], str(member["dept_name"]))
        if member["department_id"] is not None and member["dept_name"] is not None
        else None
    )
    return Principal(
        tenant_id=tenant_id,
        tenant_name=str(session["tenant_name"]),
        tenant_status=str(session["status"]),
        session_id=found["session_id"],
        user_id=session["user_id"],
        name=str(member["name"]),
        email=str(member["email"]),
        identity=identity,
        roles=frozenset(roles),
        features=expand_features(identity, granted, tenant_granted),
        department=department,
        session_expires_at=session["absolute_expires_at"],
    )
