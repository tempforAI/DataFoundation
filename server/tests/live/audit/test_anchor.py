"""操作审计的链式锚定与每日校验(05 §10;15 T-21、V-21、D-13;14 §8.2)。"""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest

from datafoundation.audit import anchor
from datafoundation.audit.anchor import anchor_tenant, verify_tenant
from datafoundation.store import Database, Tx
from datafoundation.tenancy.provision import (
    resume_tenant,
    suspend_tenant,
)
from tests.support.clock import FrozenClock
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_tenant

pytestmark = pytest.mark.live


async def db_clock(db: Database, ahead: timedelta = timedelta(0)) -> FrozenClock:
    """以库时钟为准的冻结时钟(审计行的 occurred_at 由库生成)。"""
    async with db.platform() as tx:
        now = await tx.fetchval("SELECT clock_timestamp()")
    return FrozenClock(now + ahead)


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


def test_verify_sql_error_persists_error_receipt(
    migrated_db: MetaDb, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def broken(tx: Tx, *args: object) -> None:
        # A real PostgreSQL division-by-zero aborts the current subtransaction.
        await tx.fetchval("SELECT 1 / 0")

    monkeypatch.setattr(anchor, "_verify_chain", broken)

    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        result = await verify_tenant(db, tenant, await db_clock(db))
        assert (result.status, result.anchors_checked, result.first_bad_anchor_id) == (
            "error",
            0,
            None,
        )
        async with db.in_tenant(tenant) as tx:
            assert await tx.fetchval("SELECT status FROM df.audit_integrity_checks") == "error"

    with caplog.at_level(logging.INFO, logger="datafoundation.audit.anchor"):
        run(with_db(migrated_db, body))
    assert "audit.integrity.error" in caplog.messages
    assert "audit.anchor.daily" in caplog.messages
