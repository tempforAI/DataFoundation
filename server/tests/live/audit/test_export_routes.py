"""Real audit export admission, lease, bounded pages, safe artifact and download scope."""

from __future__ import annotations

import csv
import io
import json
import secrets
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4
from zipfile import ZipFile

import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.api.export_openapi import PAGE_ROUTERS
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Settings, load_settings
from datafoundation.gateway.assembly import create_query_assembly
from datafoundation.gateway.exports.runtime import register_shared_export_worker
from datafoundation.jobs.errors import JobFailed
from datafoundation.jobs.queue import claim, finish
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.jobs.runtime import Runtime
from datafoundation.store import Database
from datafoundation.tenancy.principal import session_token_hash
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_actual_audit_export_worker_and_download(migrated_db: MetaDb, tmp_path: Path) -> None:
    root = tmp_path.resolve()
    for name in ("incoming", "files", "tmp/worker", "extensions"):
        (root / name).mkdir(parents=True, exist_ok=True)
    env = base_env(
        db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn, DF_ENGINE_MEMORY_BUDGET="1GiB"
    )
    loaded = load_settings(env, Role.SERVER)
    settings = Settings(loaded.role, {**loaded.values, "DF_DATA_DIR": str(root)})
    worker_loaded = load_settings(
        {**env, "DF_WORKER_TASK_MEMORY": "256MiB", "DF_WORKER_CONCURRENCY": "2"}, Role.WORKER
    )
    worker_settings = Settings(
        worker_loaded.role, {**worker_loaded.values, "DF_DATA_DIR": str(root)}
    )

    async def body(db: Database) -> None:
        tenant, other = await new_tenant(db), await new_tenant(db)
        audit = await new_member(db, tenant, roles=("auditreader",))
        outsider = await new_member(db, other, identity="owner")
        neighbor = await new_member(db, tenant)
        another = secrets.token_urlsafe(32)
        at = SYSTEM_CLOCK.now() - timedelta(minutes=2)
        req = uuid4()
        ds = uuid4()
        for t in (tenant, other):
            async with db.in_tenant(t) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
                await tx.execute(
                    """INSERT INTO df.access_log(tenant_id,occurred_at,request_id,channel,origin,
                    principal_kind,principal_id,principal_name,status,sql_text,datasets,tool_arguments)
                    SELECT $1,$2,$3,'sql','console','member','fixture','=cmd','ok','DO-NOT-EXPORT',
                    $4::jsonb,'{"secret":"DO-NOT-EXPORT"}' FROM generate_series(1,$5)""",
                    t,
                    at,
                    req,
                    json.dumps(
                        [{"id": str(ds), "name": "raw.orders", "password": "DO-NOT-EXPORT"}]
                    ),
                    105 if t == tenant else 1,
                )
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "INSERT INTO df.feature_grants(tenant_id,role_key,features) "
                "VALUES($1,'auditreader',ARRAY['df.audit.view'])",
                tenant,
            )
            await tx.execute(
                """INSERT INTO df.web_sessions(tenant_id,user_id,token_hash,
                idle_expires_at,absolute_expires_at)
               VALUES($1,$2,$3,clock_timestamp()+interval '30 minutes',
                clock_timestamp()+interval '1 hour')""",
                tenant,
                audit.user_id,
                session_token_hash(another),
            )
            await tx.execute(
                """INSERT INTO df.audit_log(tenant_id,occurred_at,actor_kind,actor_id,action,
                target_type,target_id,detail)
               VALUES($1,$2,'member','fixture','dataset.update','dataset',$3,'{"raw":"DO-NOT-EXPORT"}')""",
                tenant,
                at,
                str(ds),
            )
        assembly = create_query_assembly(
            settings, db, root / "extensions", container_limit_mib=2048
        )
        registry = Registry()
        worker_id = register_shared_export_worker(
            registry, worker_settings, root / "extensions", container_limit_mib=2048
        )
        entry = registry.get("audit_export_run")
        assert entry is not None
        runtime = Runtime(
            db, worker_settings, SYSTEM_CLOCK, role="worker", registry=registry, worker_id=worker_id
        )

        def headers(token: str) -> dict[str, str]:
            return {
                "cookie": f"__Host-df_session={token}; __Host-df_csrf=synthetic",
                "x-csrf-token": "synthetic",
            }

        def filters() -> dict[str, str]:
            return {
                "from": (at - timedelta(seconds=1)).isoformat(),
                "to": (at + timedelta(seconds=1)).isoformat(),
            }

        try:
            app = create_app(
                settings,
                db,
                StaticReadiness(),
                routers=PAGE_ROUTERS,
                query_service=assembly.service,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://df.test"
            ) as client:
                path = "/api/v1/audit/exports"
                payload: dict[str, object] = {
                    "kind": "access",
                    "format": "csv",
                    "filters": {**filters(), "request_id": str(req), "dataset_id": str(ds)},
                }
                assert (
                    await client.post(path, headers=headers(audit.token), json=payload)
                ).status_code == 409
                async with db.platform() as tx:
                    await tx.execute("""INSERT INTO df.df_worker_heartbeats(worker_id,host,role,
                    version,
                    started_at,beat_at) VALUES('legacy:1:export-12345678','legacy','worker','test',
                    clock_timestamp(),clock_timestamp())""")
                assert (
                    await client.post(path, headers=headers(audit.token), json=payload)
                ).status_code == 409
                await runtime._beat()
                assert (
                    await client.post(path, headers=headers(neighbor.token), json=payload)
                ).status_code == 403
                assert (
                    await client.post(
                        path, headers={"cookie": headers(audit.token)["cookie"]}, json=payload
                    )
                ).status_code == 403
                assert (
                    await client.post(
                        path,
                        headers=headers(audit.token),
                        json={
                            **payload,
                            "filters": {**filters(), "from": (at - timedelta(days=32)).isoformat()},
                        },
                    )
                ).status_code == 422

                async def submit(data: dict[str, object]) -> UUID:
                    response = await client.post(path, headers=headers(audit.token), json=data)
                    assert response.status_code == 202, response.text
                    assert (
                        response.json()["status"] == "queued" and "file_path" not in response.json()
                    )
                    return UUID(response.json()["id"])

                async def work(eid: UUID) -> None:
                    assert await claim(db, ("export_run",), 2, "old-query-worker") is None
                    job = await claim(db, ("audit_export_run",), 2, worker_id)
                    assert job is not None and job.target_id == eid
                    result = await entry.handler(JobContext(db, job, SYSTEM_CLOCK))
                    async with db.in_tenant(tenant) as tx:
                        assert await finish(tx, job, "done", result=result)

                eid = await submit(payload)
                await work(eid)
                info = await client.get(f"/api/v1/exports/{eid}", headers=headers(audit.token))
                assert info.json()["row_count"] == 105 and info.json()["status"] == "succeeded"
                linkpath = f"/api/v1/exports/{eid}/download-link"
                assert (
                    await client.post(linkpath, headers=headers(outsider.token))
                ).status_code == 404
                assert (await client.post(linkpath, headers=headers(another))).status_code == 404
                link = (await client.post(linkpath, headers=headers(audit.token))).json()["url"]
                assert (await client.get(link, headers=headers(another))).status_code == 404
                downloaded = await client.get(link, headers=headers(audit.token))
                assert downloaded.status_code == 200
                rows = list(csv.DictReader(io.StringIO(downloaded.content.decode("utf-8-sig"))))
                assert len(rows) == 105 and all(r["principal_name"] == "'=cmd" for r in rows)
                assert "DO-NOT-EXPORT" not in downloaded.text and "sql_text" not in rows[0]
                assert (await client.get(link, headers=headers(audit.token))).status_code == 404
                op = await submit(
                    {
                        "kind": "operations",
                        "format": "xlsx",
                        "filters": {
                            **filters(),
                            "action": "dataset.update",
                            "target": f"dataset:{ds}",
                        },
                    }
                )
                await work(op)
                op_link = (
                    await client.post(
                        f"/api/v1/exports/{op}/download-link", headers=headers(audit.token)
                    )
                ).json()["url"]
                book = await client.get(op_link, headers=headers(audit.token))
                assert book.status_code == 200
                with ZipFile(io.BytesIO(book.content)) as z:
                    sheet = z.read("xl/worksheets/sheet1.xml")
                    assert b"dataset.update" in sheet and b"DO-NOT-EXPORT" not in sheet
                next_id = await submit(payload)
                await work(next_id)
                next_link = (
                    await client.post(
                        f"/api/v1/exports/{next_id}/download-link", headers=headers(audit.token)
                    )
                ).json()["url"]
                pending = await submit(payload)
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.feature_grants SET features='{}' WHERE role_key='auditreader'"
                    )
                assert (
                    await client.get(next_link, headers=headers(audit.token))
                ).status_code == 404
                job = await claim(db, ("audit_export_run",), 2, worker_id)
                assert job is not None and job.target_id == pending
                with pytest.raises(JobFailed):
                    await entry.handler(JobContext(db, job, SYSTEM_CLOCK))
                async with db.in_tenant(tenant) as tx:
                    assert (
                        await tx.fetchval("SELECT status FROM df.exports WHERE id=$1", pending)
                        == "failed"
                    )
                    assert (
                        await tx.fetchval(
                            "SELECT count(*) FROM df.audit_log WHERE action='audit.export'"
                        )
                        == 4
                    )
        finally:
            assembly.close()

    run(with_db(migrated_db, body))
