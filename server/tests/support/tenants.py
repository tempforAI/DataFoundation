"""租户、成员、会话的测试数据(组织快照同步归 P1-06;这里直接写快照表,只为造出主体)。"""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from datafoundation.store import Database
from datafoundation.tenancy.principal import session_token_hash
from datafoundation.tenancy.provision import Installation, provision_tenant

BUILTIN_ROLES = ("owner", "admin", "member")


async def ensure_test_pair(db: Database) -> None:
    """Seed a synthetic paired state for direct principal/session fixtures."""
    async with db.platform() as tx:
        await tx.execute(
            """INSERT INTO df.zens_link
               (state,zens_url,client_id,issuer,protocol_version,endpoints,timezone,
                manifest,base_url,web_origin,scopes_allowed,paired_at)
               VALUES('paired','https://zens.test',$1,'zens','1.0','{}','UTC','{}',
                      'https://df.test','https://df.test',ARRAY['openid'],clock_timestamp())
               ON CONFLICT(id) DO NOTHING""",
            uuid.uuid4(),
        )


async def new_tenant(db: Database, name: str = "测试机构") -> UUID:
    await ensure_test_pair(db)
    tenant_id = uuid.uuid4()
    await provision_tenant(
        db, tenant_id, Installation(uuid.uuid4(), uuid.uuid4(), tenant_name=name)
    )
    async with db.in_tenant(tenant_id) as tx:
        await tx.execute(
            """INSERT INTO df.org_snapshots (tenant_id, authz_version, timezone, generated_at)
               VALUES ($1, 1, 'Asia/Shanghai', clock_timestamp())""",
            tenant_id,
        )
        await tx.execute(
            "UPDATE df.tenants SET org_synced_at=clock_timestamp() WHERE id=$1", tenant_id
        )
        for key in BUILTIN_ROLES:
            await tx.execute(
                "INSERT INTO df.org_roles (tenant_id, key, name, builtin)"
                " VALUES ($1, $2, $2, true)",
                tenant_id,
                key,
            )
    return tenant_id


@dataclass(frozen=True)
class Member:
    tenant_id: UUID
    user_id: UUID
    token: str


async def new_member(
    db: Database,
    tenant_id: UUID,
    *,
    identity: str = "member",
    roles: tuple[str, ...] = (),
    status: str = "active",
    department: str | None = None,
    session_hours: float = 7.5,  # 绝对上限 8 小时由 CHECK 守着(创建时刻与截止时刻各取一次库时钟)
) -> Member:
    user_id = uuid.uuid4()
    token = secrets.token_urlsafe(32)
    async with db.in_tenant(tenant_id) as tx:
        dept_id = None
        if department is not None:
            dept_id = uuid.uuid4()
            await tx.execute(
                "INSERT INTO df.org_departments (tenant_id, id, name) VALUES ($1, $2, $3)",
                tenant_id,
                dept_id,
                department,
            )
        await tx.execute(
            """INSERT INTO df.org_members
                 (tenant_id, id, name, email, status, identity, department_id)
               VALUES ($1, $2, $3, $4, $5, $6, $7)""",
            tenant_id,
            user_id,
            f"成员{str(user_id)[:4]}",
            f"{str(user_id)[:8]}@example.test",
            status,
            identity,
            dept_id,
        )
        for role in roles:
            await tx.execute(
                """INSERT INTO df.org_roles (tenant_id, key, name) VALUES ($1, $2, $2)
                   ON CONFLICT DO NOTHING""",
                tenant_id,
                role,
            )
            await tx.execute(
                "INSERT INTO df.org_member_roles (tenant_id, user_id, role_key)"
                " VALUES ($1, $2, $3)",
                tenant_id,
                user_id,
                role,
            )
        await tx.execute(
            """INSERT INTO df.web_sessions
                 (tenant_id, user_id, token_hash, idle_expires_at, absolute_expires_at)
               VALUES ($1, $2, $3, clock_timestamp() + $4, clock_timestamp() + $5)""",
            tenant_id,
            user_id,
            session_token_hash(token),
            timedelta(minutes=30),
            timedelta(hours=session_hours),
        )
    return Member(tenant_id, user_id, token)
