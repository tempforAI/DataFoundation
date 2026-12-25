"""Original app + actual P112 upload/claim/land -> locked file query settlement."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from uuid import UUID, uuid4
from zipfile import ZipFile

import httpx
import pytest
from defusedxml import ElementTree  # type: ignore[import-untyped]

from datafoundation.api.app import create_app
from datafoundation.api.export_openapi import PAGE_ROUTERS
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Settings, load_settings
from datafoundation.connect.files import routes as file_routes
from datafoundation.connect.files.task import register
from datafoundation.gateway.assembly import create_query_assembly
from datafoundation.gateway.exports import routes as export_routes
from datafoundation.gateway.exports.jobs import submit_query_csv
from datafoundation.gateway.exports.runtime import (
    register_embedded_export_runtime,
    register_shared_export_worker,
)
from datafoundation.jobs.errors import JobFailed
from datafoundation.jobs.queue import claim, finish
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.jobs.runtime import Runtime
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
                routers=(*PAGE_ROUTERS, file_routes.router, export_routes.router),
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
                actor = await resolve_session(db, member.token)
                sql = "SELECT id,phone FROM raw.orders ORDER BY id"
                export_body = {"kind": "query", "format": "csv", "sql": sql}
                generic_only = await client.post(
                    "/api/v1/exports", headers=headers(member.token), json=export_body
                )
                assert generic_only.status_code == 409
                worker_loaded = load_settings(
                    base_env(
                        db_url=migrated_db.app_dsn,
                        admin_url=migrated_db.owner_dsn,
                        DF_ENGINE_MEMORY_BUDGET="1GiB",
                        DF_WORKER_CONCURRENCY="2",
                        DF_WORKER_TASK_MEMORY="256MiB",
                    ),
                    Role.WORKER,
                )
                worker_settings = Settings(
                    worker_loaded.role, {**worker_loaded.values, "DF_DATA_DIR": str(root)}
                )
                worker_id = register_shared_export_worker(
                    registry, worker_settings, ext, container_limit_mib=2048
                )
                export_handler = registry.get("export_run")
                assert export_handler is not None
                runtime = Runtime(
                    db,
                    worker_settings,
                    SYSTEM_CLOCK,
                    role="worker",
                    registry=registry,
                    worker_id=worker_id,
                )
                await runtime._beat()
                no_csrf = await client.post(
                    "/api/v1/exports",
                    headers={"cookie": headers(member.token)["cookie"]},
                    json=export_body,
                )
                assert no_csrf.status_code == 403
                denied_export = await client.post(
                    "/api/v1/exports", headers=headers(member.token), json=export_body
                )
                assert denied_export.status_code == 403
                assert denied_export.json()["error"]["code"] == "dataset_export_forbidden"
                async with db.in_tenant(tenant) as tx:
                    assert await tx.fetchval("SELECT count(*) FROM df.exports") == 0
                    await tx.execute(
                        "UPDATE df.grants SET actions=ARRAY['discover','query','export'] "
                        "WHERE subject_ref=$1 AND resource_ref=$2",
                        str(member.user_id),
                        str(dataset["id"]),
                    )
                    await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
                submitted = await client.post(
                    "/api/v1/exports", headers=headers(member.token), json=export_body
                )
                assert submitted.status_code == 202, submitted.text
                export_id = UUID(submitted.json()["id"])
                assert (
                    "file_path" not in submitted.json() and submitted.json()["status"] == "queued"
                )
                export_job = await claim(db, ("export_run",), 2, worker_id)
                assert export_job is not None and export_job.target_id == export_id
                result = await export_handler.handler(JobContext(db, export_job, SYSTEM_CLOCK))
                async with db.in_tenant(tenant) as tx:
                    assert await finish(tx, export_job, "done", result=result)
                    row = await tx.fetchrow(
                        "SELECT status,row_count,file_path FROM df.exports WHERE id=$1", export_id
                    )
                    assert (
                        row is not None and row["status"] == "succeeded" and row["row_count"] == 1
                    )
                    export_audit = await tx.fetchrow(
                        "SELECT status,purpose,columns::text,rows_returned FROM df.access_log "
                        "WHERE export_id=$1",
                        export_id,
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
                            str(export_id),
                        )
                        == 1
                    )
                detail = await client.get(
                    f"/api/v1/exports/{export_id}", headers=headers(member.token)
                )
                assert detail.status_code == 200 and detail.json()["file_available"] is True
                listed = await client.get("/api/v1/exports", headers=headers(member.token))
                assert listed.status_code == 200 and listed.json()["total"] == 1
                assert (
                    await client.get(
                        f"/api/v1/exports/{export_id}", headers=headers(outsider.token)
                    )
                ).status_code == 404
                link = await client.post(
                    f"/api/v1/exports/{export_id}/download-link", headers=headers(member.token)
                )
                assert link.status_code == 200
                url = link.json()["url"]
                assert (await client.get(url, headers=headers(outsider.token))).status_code == 404
                downloaded = await client.get(url, headers=headers(member.token))
                assert downloaded.status_code == 200
                assert downloaded.content == b"\xef\xbb\xbfid,phone\r\n1,138****1111\r\n"
                assert downloaded.headers["cache-control"] == "no-store"
                assert (await client.get(url, headers=headers(member.token))).status_code == 404
                # Same real export grant and worker paths, but XLSX format.
                workbook_response = await client.post(
                    "/api/v1/exports",
                    headers=headers(member.token),
                    json={**export_body, "format": "xlsx"},
                )
                assert workbook_response.status_code == 202, workbook_response.text
                workbook_id = UUID(workbook_response.json()["id"])
                workbook_job = await claim(db, ("export_run",), 2, worker_id)
                assert workbook_job is not None and workbook_job.target_id == workbook_id
                workbook_result = await export_handler.handler(
                    JobContext(db, workbook_job, SYSTEM_CLOCK)
                )
                async with db.in_tenant(tenant) as tx:
                    assert await finish(tx, workbook_job, "done", result=workbook_result)
                    assert (
                        await tx.fetchval(
                            "SELECT rows_returned FROM df.access_log WHERE export_id=$1",
                            workbook_id,
                        )
                        == 1
                    )
                workbook_link = await client.post(
                    f"/api/v1/exports/{workbook_id}/download-link", headers=headers(member.token)
                )
                assert workbook_link.status_code == 200
                workbook = await client.get(
                    workbook_link.json()["url"], headers=headers(member.token)
                )
                assert workbook.status_code == 200
                assert workbook.headers["content-type"] == (
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                )
                assert workbook.headers["content-disposition"].endswith('.xlsx"')
                with ZipFile(io.BytesIO(workbook.content)) as zip:
                    root_xml = ElementTree.fromstring(zip.read("xl/worksheets/sheet1.xml"))
                    ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                    values = [
                        cell.findtext(".//x:t", namespaces=ns)
                        for cell in root_xml.findall(".//x:c", ns)
                    ]
                    assert values == ["id", "phone", "1", "138****1111"]
                # When the actual locked Excel extension is provisioned, read
                # the exact ACL-filtered workbook returned by the HTTP route.
                verified_ext = Path(
                    os.environ.get("DF_TEST_ENGINE_EXT_DIR", "/opt/df/duckdb_extensions")
                )
                if (verified_ext / "duckdb-extensions.lock").is_file():
                    from datafoundation.connect.files.snapshot import _excel_rows
                    from datafoundation.engine.factory import SnapshotSpec
                    from datafoundation.engine.worker import worker_snapshot

                    proof_job = uuid4()
                    proof_spec = SnapshotSpec(
                        root,
                        verified_ext,
                        tenant,
                        role="worker",
                        job_id=proof_job,
                        preload=("excel",),
                    )
                    with worker_snapshot(proof_spec) as engine_connection:
                        proof = (
                            root / "tmp" / "worker" / str(tenant) / str(proof_job) / "proof.xlsx"
                        )
                        proof.write_bytes(workbook.content)
                        assert list(_excel_rows(engine_connection, proof, "Export")) == [
                            ["id", "phone"],
                            ["1", "138****1111"],
                        ]
                assert (
                    await client.get(workbook_link.json()["url"], headers=headers(member.token))
                ).status_code == 404
                stale = await submit_query_csv(assembly.service, actor, sql, uuid4())
                stale_job = await claim(db, ("export_run",), 2, worker_id)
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
                # Tier 1 truly has no worker now: use the already live server
                # cache, actual embedded executor slot/heartbeat and same ACL.
                await runtime._remove_beat()
                async with db.platform() as tx:
                    await tx.execute(
                        "DELETE FROM df.df_worker_heartbeats WHERE worker_id='fixture-worker'"
                    )
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.grants SET actions=ARRAY['discover','query','export'] "
                        "WHERE subject_ref=$1 AND resource_ref=$2",
                        str(member.user_id),
                        str(dataset["id"]),
                    )
                    await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
                assert (await query(member.token)).status_code == 200
                before_generation = assembly.service.registry.snapshot(tenant).generation
                before_memory = assembly.runtime.cache.live_memory_mib
                assert before_memory >= 512
                spill = root / "tmp" / "worker" / str(tenant)
                before_spill = set(spill.iterdir())
                embedded_loaded = load_settings(
                    base_env(
                        db_url=migrated_db.app_dsn,
                        admin_url=migrated_db.owner_dsn,
                        DF_ENGINE_MEMORY_BUDGET="1GiB",
                        DF_JOBS_EMBEDDED="true",
                    ),
                    Role.SERVER,
                )
                embedded_settings = Settings(
                    embedded_loaded.role, {**embedded_loaded.values, "DF_DATA_DIR": str(root)}
                )
                embedded_app = create_app(
                    embedded_settings,
                    db,
                    StaticReadiness(),
                    routers=(*PAGE_ROUTERS, export_routes.router),
                    query_service=assembly.service,
                )
                generic = Runtime(
                    db,
                    embedded_settings,
                    SYSTEM_CLOCK,
                    role="embedded",
                    registry=Registry(),
                    worker_id="fixture:1:generic",
                )
                await generic._beat()
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=embedded_app), base_url="https://df.test"
                ) as embedded_client:
                    no_cap = await embedded_client.post(
                        "/api/v1/exports", headers=headers(member.token), json=export_body
                    )
                    assert no_cap.status_code == 409
                    embedded_registry = Registry()
                    embedded_id = register_embedded_export_runtime(
                        embedded_registry, embedded_settings, assembly.service
                    )
                    embedded_runtime = Runtime(
                        db,
                        embedded_settings,
                        SYSTEM_CLOCK,
                        role="embedded",
                        registry=embedded_registry,
                        worker_id=embedded_id,
                    )
                    await embedded_runtime._beat()
                    created = await embedded_client.post(
                        "/api/v1/exports", headers=headers(member.token), json=export_body
                    )
                    assert created.status_code == 202, created.text
                    embedded_eid = UUID(created.json()["id"])
                    await embedded_runtime.executor.run_until_idle()
                    embedded_detail = await embedded_client.get(
                        f"/api/v1/exports/{embedded_eid}", headers=headers(member.token)
                    )
                    assert embedded_detail.json()["status"] == "succeeded"
                    assert embedded_detail.json()["row_count"] == 1
                    embedded_link = await embedded_client.post(
                        f"/api/v1/exports/{embedded_eid}/download-link",
                        headers=headers(member.token),
                    )
                    assert embedded_link.status_code == 200
                    embedded_file = await embedded_client.get(
                        embedded_link.json()["url"], headers=headers(member.token)
                    )
                    assert embedded_file.content == b"\xef\xbb\xbfid,phone\r\n1,138****1111\r\n"
                    assert (
                        await embedded_client.get(
                            embedded_link.json()["url"], headers=headers(member.token)
                        )
                    ).status_code == 404
                    await embedded_runtime._remove_beat()
                await generic._remove_beat()
                assert assembly.service.registry.snapshot(tenant).generation == before_generation
                assert 512 <= assembly.runtime.cache.live_memory_mib <= before_memory
                assert set(spill.iterdir()) == before_spill
                async with db.in_tenant(tenant) as tx:
                    assert (
                        await tx.fetchval(
                            "SELECT status FROM df.access_log WHERE export_id=$1", embedded_eid
                        )
                        == "ok"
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
