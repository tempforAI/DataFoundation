"""租户开通与停用、主体解析、操作审计与链式锚定(07 §3.2;05 §2.3、§10;15 T-21、V-21、D-13)。"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta

import pytest

from datafoundation.audit.anchor import anchor_tenant, tenant_ids, verify_tenant
from datafoundation.store import Database
from datafoundation.tenancy.features import FEATURE_SET
from datafoundation.tenancy.principal import Unauthenticated, resolve_session
from datafoundation.tenancy.provision import (
    Installation,
    provision_tenant,
    resume_tenant,
    suspend_tenant,
)
from tests.live.metadb.test_isolation import with_db
from tests.support.clock import FrozenClock
from tests.support.metadb import MetaDb, run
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


@pytest.mark.req("15:V-21")
@pytest.mark.req("15:D-13")
def test_anchor_chain_verifies_and_detects_tampering(
    migrated_db: MetaDb, caplog: pytest.LogCaptureFixture
) -> None:
    async def body(db: Database) -> tuple[str, str]:
        tenant = await new_tenant(db)
        await suspend_tenant(db, tenant, "operator", await db_clock(db))
        early = await db_clock(db)
        assert await anchor_tenant(db, tenant, early) is None  # 60 秒内的行先不锚定
        later = await db_clock(db, timedelta(minutes=2))
        first = await anchor_tenant(db, tenant, later)
        assert first is not None and first.row_count == 2 and first.prev_digest is None
        await resume_tenant(db, tenant)
        second = await anchor_tenant(db, tenant, await db_clock(db, timedelta(minutes=2)))
        assert second is not None and second.prev_digest == first.digest
        assert await anchor_tenant(db, tenant, await db_clock(db, timedelta(minutes=3))) is None
        ok = await verify_tenant(db, tenant, later)
        assert (ok.status, ok.anchors_checked) == ("ok", 2)
        # 有人(数据库属主或超级用户)改了一行已锚定的审计
        await migrated_db.super_execute(
            "UPDATE df.audit_log SET target_name = 'forged' WHERE tenant_id = $1 AND seq = $2",
            tenant,
            first.from_seq,
        )
        bad = await verify_tenant(db, tenant, later)
        assert bad.first_bad_anchor_id == first.id
        async with db.in_tenant(tenant) as tx:
            rows = await tx.fetch(
                "SELECT status FROM df.audit_integrity_checks ORDER BY checked_at"
            )
        return rows[0]["status"], bad.status

    with caplog.at_level(logging.INFO, logger="datafoundation.audit.anchor"):
        statuses = run(with_db(migrated_db, body))
    assert statuses == ("ok", "mismatch")
    daily = [r for r in caplog.records if r.getMessage() == "audit.anchor.daily"]
    assert len(daily) == 2
    for field in ("tenant_id", "anchor_id", "anchored_until", "rows", "digest", "prev_digest"):
        assert hasattr(daily[0], field)
    alerts = [r for r in caplog.records if r.getMessage() == "audit.integrity.mismatch"]
    assert len(alerts) == 1 and alerts[0].levelno == logging.ERROR
