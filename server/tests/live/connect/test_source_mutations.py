"""Actual source mutation entrypoints, real PG probe CAS, sealed deletion."""

from __future__ import annotations

import asyncio
import ipaddress
from typing import Any
from uuid import UUID

import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import file_http_source, postgres, service
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.http import transport
from datafoundation.connect.source import PostgresConfig
from datafoundation.connect.source_routes import router
from datafoundation.store import Database
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant

pytest_plugins = ["tests.live.connect.test_postgres_probe"]


@pytest.mark.live
@pytest.mark.security
@pytest.mark.req("12:12-04")
def test_mounted_source_mutations_real_pg(
    migrated_db: MetaDb,
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, password, _, _, _ = target
    monkeypatch.setattr(service, "pin_target", vars(postgres)["pin_target"])
    settings = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )

    async def body(db: Database) -> None:
        await initialize_source_epoch(db, settings.master_key)
        tenant, foreign = await new_tenant(db), await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        member = await new_member(db, tenant)
        outsider = await new_member(db, foreign, identity="owner")
        for tid in (tenant, foreign):
            async with db.in_tenant(tid) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        app = create_app(settings, db, StaticReadiness(), routers=[router])

        def auth(token: str, csrf: bool = True) -> dict[str, str]:
            result = {"cookie": f"__Host-df_session={token}; __Host-df_csrf=csrf"}
            if csrf:
                result["x-csrf-token"] = "csrf"
            return result

        own, limited, other = auth(owner.token), auth(member.token), auth(outsider.token)
        path = "/api/v1/sources"

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                await reader.readuntil(b"\r\n\r\n")
                data = b'[{"amount":1}]'
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                    + f"Content-Length: {len(data)}\r\n\r\n".encode()
                    + data
                )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        async def pin(policy: EgressPolicy, host: str, requested: int) -> PinnedTarget:
            assert host == "fixture.test" and requested == port
            return PinnedTarget(host, ipaddress.ip_address("127.0.0.1"), port)

        monkeypatch.setattr(file_http_source, "pin_target", pin)
        monkeypatch.setattr(transport, "pin_target", pin)
        http_config: dict[str, Any] = {
            "spec_version": 1,
            "base_url": f"http://fixture.test:{port}",
            "auth": {"type": "bearer", "secret": "token"},
            "test_endpoint": "items",
            "read_endpoints": [
                {"key": "items", "name": "Items", "method": "GET", "path": "/items"}
            ],
        }
        source_input = {
            "type": "postgresql",
            "key": "pg_mutation",
            "name": "PG mutation",
            "config": config.model_dump(mode="json"),
            "credentials": {"password": password.reveal()},
        }
        async with (
            server,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://df.test"
            ) as api,
        ):
            created = await api.post(path, headers=own, json=source_input)
            assert created.status_code == 201, created.text
            id = UUID(created.json()["id"])
            url = f"{path}/{id}"
            assert (
                await api.patch(
                    url,
                    json={"config_version": 1, "description": "x"},
                    headers=auth(owner.token, False),
                )
            ).status_code == 403
            assert (
                await api.patch(url, json={"config_version": 1, "name": "x"}, headers=other)
            ).status_code == 404
            assert (
                await api.patch(url, json={"config_version": 1, "name": "x"}, headers=limited)
            ).status_code == 403
            assert (
                await api.patch(url, json={"config_version": 1, "key": "newkey"}, headers=own)
            ).status_code == 422
            renamed = await api.patch(
                url, json={"config_version": 1, "name": "Renamed PG"}, headers=own
            )
            assert renamed.status_code == 200 and renamed.json()["name"] == "Renamed PG", (
                renamed.text
            )
            assert renamed.json()["config_version"] == 1
            assert (await api.post(url + "/test", headers=own)).json()["ok"]
            enabled = await api.post(url + "/enable", headers=own)
            assert enabled.status_code == 200, enabled.text
            bad = config.model_dump(mode="json") | {"database": "no_such_synthetic_database"}
            rejected = await api.patch(url, json={"config_version": 1, "config": bad}, headers=own)
            assert rejected.status_code == 422, rejected.text
            unchanged = (await api.get(url, headers=own)).json()
            assert (
                unchanged["config_version"] == 1
                and unchanged["config"]["database"] == config.database
            )
            # A genuine changed connection timeout, always a real probe.
            good = config.model_dump(mode="json") | {"connect_timeout_seconds": 11}
            changed = await api.patch(
                url, json={"config_version": 1, "config": good, "name": "Verified PG"}, headers=own
            )
            assert changed.status_code == 200, changed.text
            version = changed.json()["config_version"]
            assert version == 2 and changed.json()["connectivity"]["status"] == "ok"
            assert changed.json()["name"] == "Verified PG"
            assert (
                await api.patch(url, json={"config_version": 1, "name": "stale"}, headers=own)
            ).status_code == 409
            invalid = await api.patch(
                url,
                json={"config_version": version, "credentials": {"password": "bogus-fixture"}},
                headers=own,
            )
            assert invalid.status_code == 422 and "bogus-fixture" not in invalid.text
            rotate = await api.patch(
                url,
                json={"config_version": version, "credentials": {"password": password.reveal()}},
                headers=own,
            )
            assert rotate.status_code == 200, rotate.text
            assert (
                rotate.json()["config_version"] == version + 1
                and password.reveal() not in rotate.text
            )
            # HTTP is genuinely editable only in draft/disabled states.
            h = await api.post(
                path,
                headers=own,
                json={
                    "key": "http_mutation",
                    "name": "HTTP mutation",
                    "type": "http_api",
                    "credentials": {"token": "first-synthetic-token"},
                    "config": http_config,
                },
            )
            assert h.status_code == 201, h.text
            hurl = f"{path}/{h.json()['id']}"
            updated = http_config | {
                "read_endpoints": [{**http_config["read_endpoints"][0], "path": "/next"}]
            }
            hpatch = await api.patch(
                hurl, headers=own, json={"config_version": 1, "config": updated}
            )
            assert hpatch.status_code == 200 and hpatch.json()["config_version"] == 2, hpatch.text
            hseal = await api.patch(
                hurl,
                headers=own,
                json={"config_version": 2, "credentials": {"token": "second-synthetic-token"}},
            )
            assert hseal.status_code == 200 and hseal.json()["config_version"] == 3, hseal.text
            assert "second-synthetic-token" not in hseal.text
            assert (await api.post(hurl + "/test", headers=own)).json()["ok"]
            henabled = await api.post(hurl + "/enable", headers=own)
            assert henabled.status_code == 200, henabled.text
            denied = await api.patch(
                hurl, headers=own, json={"config_version": 3, "config": http_config}
            )
            assert (
                denied.status_code == 409
                and (await api.get(hurl, headers=own)).json()["config_version"] == 3
            )
            assert (
                await api.patch(
                    hurl,
                    headers=own,
                    json={"config_version": 3, "credentials": {"token": "third-synthetic-token"}},
                )
            ).status_code == 409
            # Discovery job is a real dependency; do not pretend cascade succeeded.
            impact = await api.get(url + "/impact", headers=own)
            assert impact.status_code == 200 and impact.json()["blocked"], impact.text
            blocked = await api.post(
                url + "/disable",
                headers=own,
                json={"impact_digest": impact.json()["impact_digest"]},
            )
            assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "source_in_use"
            # A distinct draft source with no refs can be explicitly paused then erased.
            draft = await api.post(
                path, headers=own, json=source_input | {"key": "pg_empty", "name": "Empty PG"}
            )
            assert draft.status_code == 201, draft.text
            empty = UUID(draft.json()["id"])
            empty_url = f"{path}/{empty}"
            impact = await api.get(empty_url + "/impact", headers=own)
            assert impact.status_code == 200 and impact.json()["total"] == 0
            confirm = {"impact_digest": impact.json()["impact_digest"], "cascade_datasets": True}
            assert (
                await api.request("DELETE", empty_url, json=confirm, headers=own)
            ).status_code == 409
            stale = await api.post(
                empty_url + "/disable", headers=own, json={"impact_digest": "0" * 16}
            )
            assert stale.status_code == 409 and stale.json()["error"]["code"] == "impact_changed"
            assert stale.json()["error"]["details"]["impact_digest"] == confirm["impact_digest"]
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.sealed_secrets WHERE owner_id=$1", empty
                    )
                    == 1
                )
            disabled = await api.post(
                empty_url + "/disable",
                headers=own,
                json={"impact_digest": confirm["impact_digest"]},
            )
            assert disabled.status_code == 200 and disabled.json()["lifecycle"] == "disabled"
            assert (
                await api.request("DELETE", empty_url, json=confirm, headers=other)
            ).status_code == 404
            deleted = await api.request("DELETE", empty_url, json=confirm, headers=own)
            assert deleted.status_code == 204, deleted.text
            assert (await api.get(empty_url, headers=own)).status_code == 404
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.sealed_secrets WHERE owner_id=$1", empty
                    )
                    == 0
                )
                assert (
                    await tx.fetchval("SELECT lifecycle FROM df.sources WHERE id=$1", empty)
                    == "deleted"
                )

    run(with_db(migrated_db, body))
