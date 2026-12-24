from __future__ import annotations

import json
from uuid import UUID

import pytest

from datafoundation.admin import admin_main
from datafoundation.store import Database
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_tenant


@pytest.mark.live
@pytest.mark.req("15:T-21")
def test_admin_audit_verify_receipts(
    migrated_db: MetaDb, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def create(db: Database) -> UUID:
        return await new_tenant(db)

    tenant = run(with_db(migrated_db, create))
    for name, value in base_env(
        db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn
    ).items():
        monkeypatch.setenv(name, value)
    assert admin_main(["audit", "verify"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["checks"] == {"ok": 2, "mismatch": 0, "verify_error": 0}
    rows = run(
        migrated_db.owner_fetch(
            "SELECT detail->>'log_kind' AS kind,status FROM df.audit_integrity_checks"
            " WHERE tenant_id=$1 ORDER BY kind",
            tenant,
        )
    )
    assert [(r["kind"], r["status"]) for r in rows] == [("access", "ok"), ("operation", "ok")]
