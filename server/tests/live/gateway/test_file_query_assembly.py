"""Original app + actual P112 upload/claim/land -> locked file query settlement."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.api.export_openapi import PAGE_ROUTERS
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Settings, load_settings
from datafoundation.connect.files import routes as file_routes
from datafoundation.connect.files.task import register
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.gateway.assembly import create_query_assembly
from datafoundation.gateway.exports.jobs import register_export, submit_query_csv
from datafoundation.gateway.exports.repository import consume_download, issue_download
from datafoundation.gateway.rewrite import GatewayError
from datafoundation.jobs.errors import JobFailed
from datafoundation.jobs.queue import claim, finish
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant

pytestmark = pytest.mark.live


@pytest.mark.security
@pytest.mark.req("07:E-01")
def test_real_file_routes_worker_publication_and_query_audit(
    migrated_db: MetaDb, tmp_path: Path
) -> None:
    root = tmp_path.resolve()
    (root / "incoming").mkdir()
    ext = root / "extensions"
    ext.mkdir()
    (root / "files").mkdir()
    (root / "tmp" / "worker").mkdir(parents=True)
    loaded = load_settings(
        base_env(
            db_url=migrated_db.app_dsn,
            admin_url=migrated_db.owner_dsn,
            DF_ENGINE_MEMORY_BUDGET="1GiB",
        ),
        Role.SERVER,
    )
    settings = Settings(loaded.role, {**loaded.values, "DF_DATA_DIR": str(root)})

    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        other = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        member = await new_member(db, tenant)
        outsider = await new_member(db, other, identity="owner")
        for tid in (tenant, other):
            (root / "files" / str(tid)).mkdir()
            (root / "tmp" / "worker" / str(tid)).mkdir()
            async with db.in_tenant(tid) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        source = uuid4()
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.sources(id,tenant_id,key,name,type,max_concurrency,owner_id)
                VALUES($1,$2,'samples','Sample','file',1,$3)""",
                source,
                tenant,
                owner.user_id,
            )
            await tx.execute(
                "UPDATE df.feature_grants SET features=ARRAY['df.catalog.view','df.sql.use'] "
                "WHERE role_key='member'",
            )
        async with db.platform() as tx:
            await tx.execute(
                """INSERT INTO df.df_worker_heartbeats(worker_id,host,role,version,
                    started_at,beat_at)
                VALUES('fixture-worker','fixture','worker','test',clock_timestamp(),clock_timestamp())"""
            )
        assembly = create_query_assembly(settings, db, ext, container_limit_mib=2048)
        registry = Registry()
        register(registry, root, ext)
        entry = registry.get("file_ingest")
        assert entry is not None

        async def work() -> None:
            job = await claim(db, ("file_ingest",), 2, "fixture-worker")
            assert job is not None
            result = await entry.handler(JobContext(db, job, SYSTEM_CLOCK))
            async with db.in_tenant(tenant) as tx:
                assert await finish(tx, job, "done", result=result)

        def headers(token: str) -> dict[str, str]:
            return {
                "cookie": f"__Host-df_session={token}; __Host-df_csrf=synthetic",
                "x-csrf-token": "synthetic",
            }

        try:
            app = create_app(
                settings,
                db,
                StaticReadiness(),
                routers=(*PAGE_ROUTERS, file_routes.router),
                query_service=assembly.service,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://df.test"
            ) as client:
                upload = await client.post(
                    f"/api/v1/sources/{source}/files",
                    headers=headers(owner.token),
                    files={
                        "file": (
                            "orders.csv",
                            b"id,region,phone\n1,east,13800001111\n2,west,13900001111\n",
                            "text/csv",
                        ),
                        "options": (None, json.dumps({"delimiter": ","})),
                    },
                )
                assert upload.status_code == 202, upload.text
                version = upload.json()["file_version_id"]
                await work()
                land = await client.post(
                    f"/api/v1/file-versions/{version}/land",
                    headers=headers(owner.token),
                    json={"sheets": [{"name": "CSV", "table_name": "orders"}]},
                )
                assert land.status_code == 202, land.text
                await work()
                async with db.in_tenant(tenant) as tx:
                    dataset = await tx.fetchrow(
                        "SELECT id,physical::text FROM df.datasets WHERE name='orders'"
                    )
                    assert dataset is not None
                    physical = json.loads(dataset["physical"])
                    file = root / physical["path"]
                    assert file.is_file() and file.stat().st_mode & 0o222 == 0
                    columns = {
                        r["name"]: r["id"]
                        for r in await tx.fetch(
                            "SELECT id,name FROM df.dataset_columns WHERE dataset_id=$1",
                            dataset["id"],
                        )
                    }
                    await tx.execute(
                        "UPDATE df.dataset_columns SET sensitivity='masked',mask_fn='mask_phone' "
                        "WHERE id=$1",
                        columns["phone"],
                    )
                    await tx.execute(
                        """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                        resource_ref,actions,row_filter) VALUES($1,'member',$2,'dataset',$3,
                        ARRAY['discover','query'],$4::jsonb)""",
                        tenant,
                        str(member.user_id),
                        str(dataset["id"]),
                        json.dumps({"col": str(columns["region"]), "op": "eq", "value": "east"}),
                    )
                    await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")

                async def query(token: str) -> httpx.Response:
                    return await client.post(
                        "/api/v1/queries",
                        headers=headers(token),
                        json={
                            "sql": "SELECT id,phone FROM raw.orders ORDER BY id",
                            "context": "console",
                        },
                    )

                first = await query(member.token)
                assert first.status_code == 200, first.text
                assert first.json()["rows"] == [[1, "138****1111"]]
                assert [column["masked"] for column in first.json()["columns"]] == [False, True]
                assert (await query(outsider.token)).status_code == 404
                generation = assembly.service.registry.snapshot(tenant).generation
                # Source disable does not revoke an already independent immutable lake/file copy.
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.sources SET lifecycle='disabled' WHERE id=$1", source
                    )
                    await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
                retained = await query(member.token)
                assert retained.status_code == 200 and retained.json()["rows"] == [
                    [1, "138****1111"]
                ]
                assert assembly.service.registry.snapshot(tenant).generation > generation
                # A malicious metadata path cannot point to another tenant or arbitrary file.
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.datasets SET physical=$2::jsonb,updated_at=clock_timestamp() "
                        "WHERE id=$1",
                        dataset["id"],
                        json.dumps({"file_version_id": version, "path": "../../etc/passwd"}),
                    )
                assert (await query(member.token)).status_code == 404
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.datasets SET physical=$2::jsonb,updated_at=clock_timestamp() "
                        "WHERE id=$1",
                        dataset["id"],
                        json.dumps(physical),
                    )
                assert (await query(member.token)).status_code == 200
                # Actual export admission -> original queue claim -> streaming worker -> token.
                export_registry = Registry()
                register_export(export_registry, WorkerSnapshotSettings(root, ext, 256, 2, 512))
                export_handler = export_registry.get("export_run")
                assert export_handler is not None
                actor = await resolve_session(db, member.token)
                sql = "SELECT id,phone FROM raw.orders ORDER BY id"
                with pytest.raises(GatewayError, match="dataset_export_forbidden"):
                    await submit_query_csv(assembly.service, actor, sql, uuid4())
                async with db.in_tenant(tenant) as tx:
                    assert await tx.fetchval("SELECT count(*) FROM df.exports") == 0
                    await tx.execute(
                        "UPDATE df.grants SET actions=ARRAY['discover','query','export'] "
                        "WHERE subject_ref=$1 AND resource_ref=$2",
                        str(member.user_id),
                        str(dataset["id"]),
                    )
                    await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
                queued = await submit_query_csv(assembly.service, actor, sql, uuid4())
                export_job = await claim(db, ("export_run",), 2, "fixture-worker")
                assert export_job is not None and export_job.id == queued.job_id
                result = await export_handler.handler(JobContext(db, export_job, SYSTEM_CLOCK))
                async with db.in_tenant(tenant) as tx:
                    assert await finish(tx, export_job, "done", result=result)
                    row = await tx.fetchrow(
                        "SELECT status,row_count,file_path FROM df.exports WHERE id=$1", queued.id
                    )
                    assert (
                        row is not None and row["status"] == "succeeded" and row["row_count"] == 1
                    )
                    export_audit = await tx.fetchrow(
                        "SELECT status,purpose,columns::text,rows_returned FROM df.access_log "
                        "WHERE export_id=$1",
                        queued.id,
                    )
                    assert (
                        export_audit is not None
                        and export_audit["purpose"] == "export"
                        and export_audit["status"] == "ok"
                    )
                    assert export_audit["rows_returned"] == 1
                    assert {c["column"] for c in json.loads(export_audit["columns"])} == {
                        "id",
                        "phone",
                    }
                    assert (
                        await tx.fetchval(
                            "SELECT count(*) FROM df.audit_log WHERE action='export.create' "
                            "AND target_id=$1",
                            str(queued.id),
                        )
                        == 1
                    )
                link = await issue_download(db, root, actor, queued.id)
                with await consume_download(db, root, actor, queued.id, link.token) as stream:
                    assert stream.read() == b"\xef\xbb\xbfid,phone\r\n1,138****1111\r\n"
                stale = await submit_query_csv(assembly.service, actor, sql, uuid4())
                stale_job = await claim(db, ("export_run",), 2, "fixture-worker")
                assert stale_job is not None and stale_job.id == stale.job_id
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.grants SET actions=ARRAY['discover','query'] "
                        "WHERE subject_ref=$1 AND resource_ref=$2",
                        str(member.user_id),
                        str(dataset["id"]),
                    )
                    await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
                with pytest.raises(JobFailed, match="dataset_export_forbidden"):
                    await export_handler.handler(JobContext(db, stale_job, SYSTEM_CLOCK))
                async with db.in_tenant(tenant) as tx:
                    failed = await tx.fetchrow(
                        "SELECT status,file_path FROM df.exports WHERE id=$1", stale.id
                    )
                    assert (
                        failed is not None
                        and failed["status"] == "failed"
                        and failed["file_path"] is None
                    )
                    assert (
                        await tx.fetchval(
                            "SELECT status FROM df.access_log WHERE export_id=$1", stale.id
                        )
                        == "denied"
                    )
                # Actual stored query is audited; no filesystem path/Parquet data in audit values.
                async with db.in_tenant(tenant) as tx:
                    audit = await tx.fetch(
                        "SELECT status,rows_returned,sql_text,rewritten_hash FROM df.access_log "
                        "WHERE channel='sql'"
                    )
                    assert any(r["status"] == "ok" and r["rows_returned"] == 1 for r in audit)
                    assert all(
                        physical["path"] not in str(r) and "13800001111" not in str(r)
                        for r in audit
                    )
        finally:
            assert assembly.close()

    run(with_db(migrated_db, body))
