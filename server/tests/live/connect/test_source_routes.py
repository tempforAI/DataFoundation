"""Actual typed source pages: PostgreSQL, file worker and real fixture HTTP."""

from __future__ import annotations

import asyncio
import ipaddress
import json
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, Settings, load_settings
from datafoundation.connect import file_http_source, postgres, service
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.files import routes as file_routes
from datafoundation.connect.files.task import register as register_file
from datafoundation.connect.http import transport
from datafoundation.connect.source import PostgresConfig
from datafoundation.connect.source_routes import router
from datafoundation.jobs.queue import claim, finish
from datafoundation.jobs.registry import JobContext, Registry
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
def test_mounted_source_pages_real_connectors(
    migrated_db: MetaDb,
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, password, _, _, _ = target
    monkeypatch.setattr(service, "pin_target", vars(postgres)["pin_target"])
    root = tmp_path.resolve()
    for name in ("incoming", "files", "tmp/worker", "extensions"):
        (root / name).mkdir(parents=True)
    loaded = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )
    settings = Settings(loaded.role, {**loaded.values, "DF_DATA_DIR": str(root)})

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
        calls: list[bytes] = []

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                hdr = await reader.readuntil(b"\r\n\r\n")
                calls.append(hdr)
                data = b'[{"id":1,"name":"fixture"}]'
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
            return PinnedTarget(host, ipaddress.ip_address("127.0.0.1"), requested)

        monkeypatch.setattr(transport, "pin_target", pin)
        monkeypatch.setattr(file_http_source, "pin_target", pin)
        app = create_app(settings, db, StaticReadiness(), routers=[router, file_routes.router])

        def headers(token: str, csrf: bool = True) -> dict[str, str]:
            result = {"cookie": f"__Host-df_session={token}; __Host-df_csrf=csrf"}
            if csrf:
                result["x-csrf-token"] = "csrf"
            return result

        own = headers(owner.token)
        other = headers(outsider.token)
        limited = headers(member.token)
        path = "/api/v1/sources"
        pg_input = {
            "type": "postgresql",
            "key": "pg_customer",
            "name": "Customer PostgreSQL",
            "config": config.model_dump(mode="json"),
            "credentials": {"password": password.reveal()},
        }
        http_input = {
            "type": "http_api",
            "key": "api_inventory",
            "name": "Inventory HTTP",
            "credentials": {"token": "synthetic-http-token"},
            "config": {
                "spec_version": 1,
                "base_url": f"http://fixture.test:{port}",
                "auth": {"type": "bearer", "secret": "token"},
                "test_endpoint": "items",
                "read_endpoints": [
                    {
                        "key": "items",
                        "name": "Items",
                        "method": "GET",
                        "path": "/items",
                        "fields": [{"name": "id", "type": "integer", "path": "$.id"}],
                    }
                ],
            },
        }
        file_input = {"type": "file", "key": "file_import", "name": "File uploads", "config": {}}
        async with (
            server,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://df.test"
            ) as api,
        ):
            assert (await api.get(path)).status_code == 401
            assert (await api.post(path, json=pg_input)).status_code == 401
            assert (
                await api.post(path, json=pg_input, headers=headers(owner.token, False))
            ).status_code == 403
            assert (await api.post(path, json=pg_input, headers=limited)).status_code == 403
            test = await api.post(path + "/test", json=pg_input, headers=own)
            assert test.status_code == 200 and test.json()["ok"], test.text
            assert (await api.get(path, headers=own)).json()["total"] == 0
            pg = await api.post(path, json=pg_input, headers=own)
            assert pg.status_code == 201, pg.text
            source = pg.json()
            assert source["lifecycle"] == "draft" and source["credentials"]["password"]["set"]
            assert (
                source["connectivity"]["status"] == "unknown"
                and source["discovery"]["status"] == "never"
            )
            assert password.reveal() not in pg.text and "ciphertext" not in pg.text
            pg_path = path + "/" + source["id"]
            assert (await api.get(pg_path, headers=other)).status_code == 404
            assert (await api.get(pg_path, headers=limited)).status_code == 404
            assert (await api.post(pg_path + "/enable", headers=own)).status_code == 409
            verified = await api.post(pg_path + "/test", headers=own)
            assert verified.status_code == 200 and verified.json()["ok"], verified.text
            enabled = await api.post(pg_path + "/enable", headers=own)
            assert enabled.status_code == 200 and enabled.json()["lifecycle"] == "enabled", (
                enabled.text
            )
            assert enabled.json()["discovery"]["status"] == "running"
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.df_jobs WHERE kind='source_discovery' "
                        "AND target_id=$1",
                        UUID(source["id"]),
                    )
                    == 1
                )
                await tx.execute(
                    """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                    resource_ref,actions)
                    VALUES($1,'member',$2,'source',$3,ARRAY['discover'])""",
                    tenant,
                    str(member.user_id),
                    source["id"],
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            member_view = await api.get(pg_path, headers=limited)
            assert member_view.status_code == 200
            assert member_view.json()["my_actions"] == ["discover"]
            assert (await api.get(pg_path, headers=own)).json()["my_actions"] == [
                "discover",
                "manage",
            ]
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.grants SET actions=ARRAY['discover','manage'] WHERE subject_ref=$1",
                    str(member.user_id),
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            assert (await api.get(pg_path, headers=limited)).json()["my_actions"] == ["discover"]
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.feature_grants SET "
                    "features=ARRAY['df.catalog.view','df.source.manage'] "
                    "WHERE role_key='member'"
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            assert (await api.get(pg_path, headers=limited)).json()["my_actions"] == [
                "discover",
                "manage",
            ]
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.grants SET actions=ARRAY['discover'] WHERE subject_ref=$1",
                    str(member.user_id),
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            assert (await api.get(pg_path, headers=limited)).json()["my_actions"] == ["discover"]
            assert (await api.post(pg_path + "/test", headers=limited)).status_code == 403
            assert (
                await api.post(path, json={**pg_input, "type": "mysql"}, headers=own)
            ).status_code == 422
            http = await api.post(path, json=http_input, headers=own)
            assert http.status_code == 201, http.text
            assert (
                "synthetic-http-token" not in http.text
                and http.json()["credentials"]["token"]["set"]
            )
            api_path = path + "/" + http.json()["id"]
            assert (await api.post(api_path + "/test", headers=own)).json()["ok"]
            api_enabled = await api.post(api_path + "/enable", headers=own)
            assert (
                api_enabled.status_code == 200 and api_enabled.json()["lifecycle"] == "enabled"
            ), api_enabled.text
            assert b"Bearer synthetic-http-token" in calls[-1]
            file = await api.post(path, json=file_input, headers=own)
            assert file.status_code == 201, file.text
            fid = file.json()["id"]
            fpath = path + "/" + fid
            assert not file.json()["credentials"]
            assert (await api.post(fpath + "/enable", headers=own)).status_code == 409
            assert not (await api.post(fpath + "/test", headers=own)).json()["ok"]
            async with db.platform() as tx:
                await tx.execute("""INSERT INTO df.df_worker_heartbeats
                    (worker_id,host,role,version,started_at,beat_at)
                    VALUES('fixture-file-worker','fixture','worker','test',clock_timestamp(),clock_timestamp())""")
            uploaded = await api.post(
                fpath + "/files",
                headers=own,
                files={
                    "file": ("sample.csv", b"id,name\n1,fixture\n", "text/csv"),
                    "options": (None, json.dumps({"delimiter": ","})),
                },
            )
            assert uploaded.status_code == 202, uploaded.text
            registry = Registry()
            register_file(registry, root, root / "extensions")
            job = await claim(db, ("file_ingest",), 2, "fixture-file-worker")
            assert job is not None
            entry = registry.get("file_ingest")
            assert entry is not None
            result = await entry.handler(JobContext(db, job, SYSTEM_CLOCK))
            async with db.in_tenant(tenant) as tx:
                assert await finish(tx, job, "done", result=result)
            assert (await api.post(fpath + "/test", headers=own)).json()["ok"]
            f_enabled = await api.post(fpath + "/enable", headers=own)
            assert f_enabled.status_code == 200 and f_enabled.json()["lifecycle"] == "enabled", (
                f_enabled.text
            )
            listing = await api.get(path, headers=own)
            assert listing.status_code == 200 and listing.json()["total"] == 3, listing.text
            assert (await api.get(path, headers=other)).json()["total"] == 0
            assert (await api.get(path, headers=limited)).json()["total"] == 1
            filtered = await api.get(path + "?type=http_api&limit=1&sort=-updated_at", headers=own)
            assert (
                filtered.json()["total"] == 1
                and filtered.json()["items"][0]["id"] == http.json()["id"]
            )
            summary = await api.get(path + "/summary", headers=own)
            assert summary.status_code == 200 and summary.json()["by_lifecycle"]["enabled"] == 3
            assert (await api.get(path + "/summary", headers=limited)).json()["total"] == 1
            assert (
                password.reveal() not in listing.text and "synthetic-http-token" not in listing.text
            )

    run(with_db(migrated_db, body))
