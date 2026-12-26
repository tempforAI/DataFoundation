"""租户开通、停用、恢复(05 §2.3 要点;07 §3.2 初始引导;14 §4.1 第 4 步、§4.3 第 4 步)。

开通在**一个租户事务**里完成(`tenants` 的行级安全 `tenant_self` 要求先设上下文为该租户):
`tenants` → `zens_installations` → `tenant_settings` → `ai_settings` → 种子功能点与种子授权 →
操作审计 `tenant.provision`。重复调用是幂等的(安装清单每 60 秒刷新一次,14 §4.3):已存在的租户只更新
名称与安装信息,种子只在首次开通时写。

湖仓目录账号与模式(档 2,08 §4.2)以 `df_owner` 建,归引擎与湖仓的包(P1-07 / P2),不在这里。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from uuid import UUID

from datafoundation.audit.oplog import SYSTEM, Actor, record
from datafoundation.clock import Clock
from datafoundation.store import Database, Tx
from datafoundation.tenancy.features import SEED_FEATURES

SUSPEND_REASONS = ("installation_disabled", "installation_revoked", "operator")
# 07 §3.2:主体 role:admin、资源 all、动作 discover query export manage、不限行、列默认可见。
SEED_GRANT_ACTIONS = ("discover", "query", "export", "manage")


@dataclass(frozen=True)
class Installation:
    """主程序里本租户的安装(03 §4.3 `installations` 的一项)。"""

    installation_id: UUID
    service_account_id: UUID
    status: str = "active"  # active / disabled / revoked
    scopes: tuple[str, ...] = field(default=())
    tenant_name: str = ""


@dataclass(frozen=True)
class ProvisionResult:
    tenant_id: UUID
    created: bool


async def provision_tenant(
    db: Database, tenant_id: UUID, installation: Installation, *, actor: Actor = SYSTEM
) -> ProvisionResult:
    async with db.in_tenant(tenant_id) as tx:
        created = bool(
            await tx.fetchval(
                """INSERT INTO df.tenants (id, name) VALUES ($1, $2)
                   ON CONFLICT (id) DO UPDATE
                     SET name = EXCLUDED.name, updated_at = clock_timestamp()
                   RETURNING (xmax = 0)""",
                tenant_id,
                installation.tenant_name[:100],
            )
        )
        await tx.execute(
            """INSERT INTO df.zens_installations
                 (tenant_id, installation_id, service_account_id, scopes, status, tenant_name)
               VALUES ($1, $2, $3, $4, $5, $6)
               ON CONFLICT (tenant_id) DO UPDATE
                 SET installation_id = EXCLUDED.installation_id,
                     service_account_id = EXCLUDED.service_account_id,
                     scopes = EXCLUDED.scopes, status = EXCLUDED.status,
                     tenant_name = EXCLUDED.tenant_name, synced_at = clock_timestamp()""",
            tenant_id,
            installation.installation_id,
            installation.service_account_id,
            list(installation.scopes),
            installation.status,
            installation.tenant_name,
        )
        if created:
            await _seed(tx, tenant_id)
            await record(
                tx,
                tenant_id=tenant_id,
                action="tenant.provision",
                actor=actor,
                target_type="tenant",
                target_id=str(tenant_id),
                target_name=installation.tenant_name,
                detail={
                    "installation_id": str(installation.installation_id),
                    "seed_features": {k: list(v) for k, v in SEED_FEATURES.items()},
                    "seed_grant": {"subject": "role:admin", "resource": "all"},
                },
            )
    return ProvisionResult(tenant_id, created)


async def _seed(tx: Tx, tenant_id: UUID) -> None:
    await tx.execute(
        "INSERT INTO df.tenant_settings (tenant_id) VALUES ($1) ON CONFLICT DO NOTHING", tenant_id
    )
    await tx.execute(
        "INSERT INTO df.ai_settings (tenant_id) VALUES ($1) ON CONFLICT DO NOTHING", tenant_id
    )
    for role_key, features in SEED_FEATURES.items():
        await tx.execute(
            """INSERT INTO df.feature_grants (tenant_id, role_key, features)
               VALUES ($1, $2, $3) ON CONFLICT DO NOTHING""",
            tenant_id,
            role_key,
            list(features),
        )
    await tx.execute(
        """INSERT INTO df.grants
             (tenant_id, subject_type, subject_ref, resource_type, actions, column_default, note)
           VALUES ($1, 'role', 'admin', 'all', $2, 'visible', '租户开通时的种子授权(07 §3.2)')""",
        tenant_id,
        list(SEED_GRANT_ACTIONS),
    )


async def suspend_tenant(
    db: Database, tenant_id: UUID, reason: str, clock: Clock, *, actor: Actor = SYSTEM
) -> int:
    """停用:状态置 suspended,结束全部在线会话(`tenant_suspended`);返回结束的会话数。数据保留。"""
    if reason not in SUSPEND_REASONS:
        raise ValueError(f"未知的停用原因 {reason}")
    async with db.in_tenant(tenant_id) as tx:
        before = await tx.fetchrow(
            "SELECT status, suspended_reason FROM df.tenants WHERE id = $1 FOR UPDATE", tenant_id
        )
        if before is None:
            raise LookupError("租户不存在")
        # A background installation refresh may have read the state before an
        # operator suspended it. Recheck under this tenant row lock; installation
        # status cannot replace the explicit operator suspension.
        effective = "operator" if before["suspended_reason"] == "operator" else reason
        changed = before["status"] != "suspended" or before["suspended_reason"] != effective
        if changed:
            await tx.execute(
                """UPDATE df.tenants SET status = 'suspended', suspended_reason = $2,
                          policy_version=policy_version+1,
                          updated_at = clock_timestamp() WHERE id = $1""",
                tenant_id,
                effective,
            )
        ended = await tx.fetchval(
            """WITH e AS (
                 UPDATE df.web_sessions SET ended_at = $2, end_reason = 'tenant_suspended'
                  WHERE tenant_id = $1 AND ended_at IS NULL RETURNING 1)
               SELECT count(*) FROM e""",
            tenant_id,
            clock.now(),
        )
        if changed or ended:
            await record(
                tx,
                tenant_id=tenant_id,
                action="tenant.suspend",
                actor=actor,
                target_type="tenant",
                target_id=str(tenant_id),
                before=dict(before),
                after={"status": "suspended", "suspended_reason": effective},
                detail={"sessions_ended": int(ended)},
            )
    return int(ended)


async def resume_tenant(
    db: Database,
    tenant_id: UUID,
    *,
    actor: Actor = SYSTEM,
    automatic: bool = False,
    operator_only: bool = False,
) -> bool:
    """Reconcile explicit operator and upstream suspensions without stale reads.

    Runtime recovery cannot lift an operator hold. A CLI operator can lift only
    an operator hold when the recorded paired installation is still fresh and
    active. Neither path bypasses the ordinary session/organization checks.
    """
    if automatic and operator_only:
        raise ValueError("invalid resume mode")
    async with db.in_tenant(tenant_id) as tx:
        if automatic or operator_only:
            # Serialize with reset_pairing without taking a link row lock before
            # tenant locks (snapshot publication updates the link afterwards).
            # A concurrent pairing lifecycle operation is reason to fail closed,
            # not to wait and accidentally accept an old installation snapshot.
            pairing_idle = await tx.fetchval(
                "SELECT pg_try_advisory_xact_lock(df.advisory_key('df_pairing'))"
            )
            if (
                pairing_idle is not True
                or await tx.fetchval("SELECT state FROM df.zens_link WHERE id=1") != "paired"
            ):
                return False
        before = await tx.fetchrow(
            "SELECT status,suspended_reason FROM df.tenants WHERE id=$1 FOR UPDATE", tenant_id
        )
        if before is None or before["status"] != "suspended":
            return False
        if automatic and before["suspended_reason"] == "operator":
            return False
        if operator_only and before["suspended_reason"] != "operator":
            return False
        if automatic or operator_only:
            valid = await tx.fetchval(
                """SELECT status='active' AND synced_at>clock_timestamp()-interval '15 minutes'
                   FROM df.zens_installations WHERE tenant_id=$1 FOR SHARE""",
                tenant_id,
            )
            if valid is not True:
                return False
        await tx.execute(
            """UPDATE df.tenants SET status = 'active', suspended_reason = '',
                         policy_version=policy_version+1,updated_at=clock_timestamp()
                 WHERE id=$1""",
            tenant_id,
        )
        await record(
            tx,
            tenant_id=tenant_id,
            action="tenant.resume",
            actor=actor,
            target_type="tenant",
            target_id=str(tenant_id),
            before=dict(before),
            after={"status": "active", "suspended_reason": ""},
        )
        return True
