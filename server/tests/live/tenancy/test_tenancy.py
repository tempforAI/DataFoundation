"""租户开通与停用、主体解析(07 §3.2、§3.3;05 §2.3)。"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from datafoundation.audit.anchor import tenant_ids
from datafoundation.store import Database
from datafoundation.tenancy.features import FEATURE_SET
from datafoundation.tenancy.principal import Unauthenticated, resolve_session
from datafoundation.tenancy.provision import (
    Installation,
    provision_tenant,
    resume_tenant,
    suspend_tenant,
)
from tests.support.clock import FrozenClock
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant

pytestmark = pytest.mark.live


async def db_clock(db: Database, ahead: timedelta = timedelta(0)) -> FrozenClock:
    """以库时钟为准的冻结时钟(审计行的 occurred_at 由库生成)。"""
    async with db.platform() as tx:
        now = await tx.fetchval("SELECT clock_timestamp()")
    return FrozenClock(now + ahead)


def test_provision_is_idempotent_and_seeds_once(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant = uuid.uuid4()
        install = Installation(uuid.uuid4(), uuid.uuid4(), tenant_name="甲")
        assert (await provision_tenant(db, tenant, install)).created
        renamed = Installation(
            install.installation_id, install.service_account_id, tenant_name="甲'"
        )
        assert not (await provision_tenant(db, tenant, renamed)).created
        async with db.in_tenant(tenant) as tx:
            grants = {
                r["role_key"]: set(r["features"])
                for r in await tx.fetch("SELECT role_key, features FROM df.feature_grants")
            }
            assert grants == {"admin": set(FEATURE_SET), "member": {"df.catalog.view"}}
            seed = await tx.fetch(
                "SELECT subject_type, subject_ref, resource_type, actions FROM df.grants"
            )
            assert [(r["subject_type"], r["subject_ref"], r["resource_type"]) for r in seed] == [
                ("role", "admin", "all")
            ]
            assert set(seed[0]["actions"]) == {"discover", "query", "export", "manage"}
            assert await tx.fetchval("SELECT name FROM df.tenants") == "甲'"
            audits = await tx.fetch("SELECT action, actor_kind FROM df.audit_log")
            assert [(a["action"], a["actor_kind"]) for a in audits] == [
                ("tenant.provision", "system")
            ]

    run(with_db(migrated_db, body))


def test_principal_features_follow_identity_roles_and_status(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner", department="财务部")
        admin = await new_member(db, tenant, identity="admin")
        member = await new_member(db, tenant)
        disabled = await new_member(db, tenant, status="disabled")
        p_owner = await resolve_session(db, owner.token)
        assert p_owner.features == FEATURE_SET
        assert p_owner.department is not None and p_owner.department.name == "财务部"
        assert (await resolve_session(db, admin.token)).features == FEATURE_SET
        assert (await resolve_session(db, member.token)).features == {"df.catalog.view"}
        for token in (disabled.token, "not-a-session", ""):
            with pytest.raises(Unauthenticated):
                await resolve_session(db, token)

    run(with_db(migrated_db, body))


def test_suspend_ends_sessions_and_is_audited_and_resume_restores(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        member = await new_member(db, tenant)
        clock = await db_clock(db)
        with pytest.raises(ValueError, match="未知的停用原因"):
            await suspend_tenant(db, tenant, "bored", clock)
        assert await suspend_tenant(db, tenant, "installation_disabled", clock) == 1
        with pytest.raises(Unauthenticated):
            await resolve_session(db, member.token)
        assert await tenant_ids(db) == [tenant]
        await resume_tenant(db, tenant)
        async with db.in_tenant(tenant) as tx:
            assert await tx.fetchval("SELECT status FROM df.tenants") == "active"
            assert (
                await tx.fetchval(
                    "SELECT end_reason FROM df.web_sessions WHERE user_id = $1", member.user_id
                )
                == "tenant_suspended"
            )
            actions = [
                r["action"] for r in await tx.fetch("SELECT action FROM df.audit_log ORDER BY seq")
            ]
        assert actions == ["tenant.provision", "tenant.suspend", "tenant.resume"]

    run(with_db(migrated_db, body))
