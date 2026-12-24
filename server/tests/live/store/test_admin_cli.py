"""Real synthetic PG roundtrip for df-admin migrate/status."""

from __future__ import annotations

import json

import pytest

from datafoundation.admin import admin_main
from tests.support.env import base_env
from tests.support.metadb import MetaDb

pytestmark = pytest.mark.live


@pytest.mark.req("14:14-30")
def test_admin_migrate_check_status(
    ns_empty_db: MetaDb, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = base_env(db_url=ns_empty_db.app_dsn, admin_url=ns_empty_db.owner_dsn)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert admin_main(["migrate"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["applied"]
    assert admin_main(["migrate", "--check"]) == 0
    assert json.loads(capsys.readouterr().out) == {"pending": []}
    assert admin_main(["status", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["paired"] is False
    assert data["tenant_count"] == 0
    assert data["migration_pending"] == []
