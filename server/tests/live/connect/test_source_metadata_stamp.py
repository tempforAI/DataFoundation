"""A previously displayed source metadata timestamp cannot overwrite a later edit."""

from __future__ import annotations

import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.config import Role, load_settings
from datafoundation.connect.source_routes import router
from datafoundation.store import Database
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant


@pytest.mark.live
@pytest.mark.security
@pytest.mark.req("12:12-04")
def test_stale_ui_timestamp_does_not_overwrite_metadata(migrated_db: MetaDb) -> None:
    settings = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )

    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
            )
            await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        app = create_app(settings, db, StaticReadiness(), routers=[router])
        auth = {"cookie": f"__Host-df_session={owner.token}; __Host-df_csrf=x", "x-csrf-token": "x"}
        path = "/api/v1/sources"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as api:
            source = await api.post(
                path,
                headers=auth,
                json={"key": "file_stamp", "name": "Original file", "type": "file", "config": {}},
            )
            assert source.status_code == 201, source.text
            url = f"{path}/{source.json()['id']}"
            first = (await api.get(url, headers=auth)).json()
            stamp = first["updated_at"]
            patch = {"config_version": first["config_version"], "if_updated_at": stamp}
            modified = await api.patch(
                url, headers=auth, json=patch | {"name": "First user's change"}
            )
            assert modified.status_code == 200, modified.text
            assert modified.json()["config_version"] == first["config_version"]
            assert modified.json()["updated_at"] != stamp
            rejected = await api.patch(
                url, headers=auth, json=patch | {"name": "Stale second edit"}
            )
            assert (
                rejected.status_code == 409
                and rejected.json()["error"]["code"] == "version_conflict"
            )
            for bad in (None, 123, "2026-12-24T00:00:00"):
                denied = await api.patch(
                    url, headers=auth, json=patch | {"if_updated_at": bad, "name": "Wrong"}
                )
                assert denied.status_code == 422, denied.text
            current = (await api.get(url, headers=auth)).json()
            assert current["name"] == "First user's change"
            assert current["updated_at"] == modified.json()["updated_at"]
            legacy = await api.patch(
                url,
                headers=auth,
                json={"config_version": current["config_version"], "description": "Legacy client"},
            )
            assert legacy.status_code == 200 and legacy.json()["name"] == current["name"]

    run(with_db(migrated_db, body))
