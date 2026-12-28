"""One ordinary owner CSV scenario, not the full C-30 or S-10 acceptance gate."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Settings, load_settings
from datafoundation.connect import source_routes
from datafoundation.connect.files import routes, task
from datafoundation.engine.factory import SnapshotSpec, open_locked_snapshot
from datafoundation.jobs.executor import Executor
from datafoundation.jobs.registry import Registry
from datafoundation.pipeline.lineage_read import LineageRead, parse_node
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant


@pytest.mark.live
@pytest.mark.req("06:C-30")
def test_owner_csv_preview_land_native_and_catalog(migrated_db: MetaDb, tmp_path: Path) -> None:
    root = tmp_path.resolve()
    for rel in ("incoming", "files", "tmp/worker", "extensions"):
        (root / rel).mkdir(parents=True)
    loaded = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )
    settings = Settings(loaded.role, {**loaded.values, "DF_DATA_DIR": str(root)})
    data = b"code,amount\n001,1234\n002,1.250\n003,-0.005\n"
    digest = hashlib.sha256(data).hexdigest()

    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp() "
                "WHERE id=$1",
                tenant,
            )
            await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
            assert (
                await tx.fetchval("SELECT file_bytes_used FROM df.tenants WHERE id=$1", tenant) == 0
            )
        principal = await resolve_session(db, owner.token)
        assert principal.tenant_id == tenant and principal.user_id == owner.user_id
        assert principal.identity == "owner" and principal.has("df.source.manage")

        # Existing synthetic deployment-presence fixture; no claim of a separate daemon.
        worker_id = "file-fixture:1:abcd"
        async with db.platform() as tx:
            await tx.execute(
                """INSERT INTO df.df_worker_heartbeats
                    (worker_id,host,role,version,started_at,beat_at)
                    VALUES($1,'file-fixture','worker','test',
                    clock_timestamp(),clock_timestamp())""",
                worker_id,
            )
        registry = Registry()
        task.register(registry, root, root / "extensions")
        executor = Executor(
            db,
            registry,
            SYSTEM_CLOCK,
            worker_id=worker_id,
            role="worker",
            concurrency=1,
            tenant_limit=2,
        )
        assert executor.kinds == ["file_ingest"]

        app = create_app(
            settings, db, StaticReadiness(), routers=[source_routes.router, routes.router]
        )
        headers = {
            "cookie": f"__Host-df_session={owner.token}; __Host-df_csrf=fixture",
            "x-csrf-token": "fixture",
        }

        async def assert_done(job: UUID, version: UUID, expected: dict[str, int]) -> None:
            async with db.in_tenant(tenant) as tx:
                row = await tx.fetchrow(
                    """SELECT kind,target_id,requested_by,status,attempts,finished_at,
                              locked_until,result::text FROM df.df_jobs WHERE id=$1""",
                    job,
                )
                assert row is not None
                assert row["kind"] == "file_ingest" and row["target_id"] == version
                assert row["requested_by"] == owner.user_id
                assert row["status"] == "done" and row["attempts"] == 1
                assert row["finished_at"] is not None and row["locked_until"] is None
                assert json.loads(row["result"]) == expected

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as client:
            created = await client.post(
                "/api/v1/sources",
                headers=headers,
                json={"key": "samples", "name": "Sample", "type": "file", "config": {}},
            )
            assert created.status_code == 201
            source_body = created.json()
            assert source_body["type"] == "file" and source_body["lifecycle"] == "draft"
            assert set(source_body["my_actions"]) == {"discover", "manage"}
            source = UUID(source_body["id"])

            uploaded = await client.post(
                f"/api/v1/sources/{source}/files",
                headers=headers,
                files={
                    "file": ("sample.csv", data, "text/csv"),
                    "options": (
                        None,
                        json.dumps({"format": "csv", "delimiter": ",", "header": "true"}),
                    ),
                },
            )
            assert uploaded.status_code == 202
            version = UUID(uploaded.json()["file_version_id"])
            parse_job = UUID(uploaded.json()["job_id"])
            version_path = f"/api/v1/file-versions/{version}"
            view = await client.get(version_path, headers=headers)
            assert view.status_code == 200
            row = view.json()
            assert row["status"] == "uploaded" and row["size_bytes"] == len(data)
            assert row["sha256"] == digest and row["file_name"] == "sample.csv"

            # Real executor claims the scheduled parse row and writes its own terminal result.
            await executor.run_until_idle()
            assert executor.running_jobs == 0
            await assert_done(parse_job, version, {"sheet_count": 1, "selected_count": 1})
            view = await client.get(version_path, headers=headers)
            assert view.status_code == 200
            row = view.json()
            assert row["format"] == "csv" and row["status"] == "ready"
            assert row["sheets"] == [
                {
                    "name": "CSV",
                    "hidden": False,
                    "selected": True,
                    "rows": 3,
                    "cols": 2,
                    "columns": [
                        {"name": "code", "type": "string", "logical_type": "string"},
                        {"name": "amount", "type": "decimal", "logical_type": "decimal(7,3)"},
                    ],
                }
            ]

            # Preview is not publication. Explicit legal landing follows this check.
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.datasets WHERE space='raw' AND name='selected'"
                    )
                    == 0
                )
                assert (
                    await tx.fetchval("SELECT file_bytes_used FROM df.tenants WHERE id=$1", tenant)
                    == len(data)
                )
            assert list((root / "files" / str(tenant)).iterdir()) == []

            queued = await client.post(
                f"{version_path}/land",
                headers=headers,
                json={"sheets": [{"name": "CSV", "table_name": "selected"}]},
            )
            assert queued.status_code == 202
            land_job = UUID(queued.json()["job_id"])
            assert land_job != parse_job
            await executor.run_until_idle()
            assert executor.running_jobs == 0
            await assert_done(land_job, version, {"dataset_count": 1, "row_count": 3})

        relative = f"files/{tenant}/{source}/{version}/selected.parquet"
        path = root / relative
        assert path.is_file()
        async with db.in_tenant(tenant) as tx:
            dataset = await tx.fetchrow(
                """SELECT id,kind,storage,origin,physical::text,owner_id,created_by,
                          row_estimate FROM df.datasets WHERE space='raw' AND name='selected'"""
            )
            assert dataset is not None
            assert (dataset["kind"], dataset["storage"], dataset["origin"]) == (
                "lake",
                "file_snapshot",
                "upload",
            )
            assert dataset["owner_id"] == dataset["created_by"] == owner.user_id
            assert dataset["row_estimate"] == 3
            assert json.loads(dataset["physical"]) == {
                "file_version_id": str(version),
                "path": relative,
            }
            dataset_id = dataset["id"]
            columns = await tx.fetch(
                """SELECT ordinal,name,logical_type::text,engine_type,sensitivity_pending
                   FROM df.dataset_columns WHERE dataset_id=$1 ORDER BY ordinal""",
                dataset_id,
            )
            assert [
                (
                    c["ordinal"],
                    c["name"],
                    c["logical_type"],
                    c["engine_type"],
                    c["sensitivity_pending"],
                )
                for c in columns
            ] == [
                (1, "code", "string", "VARCHAR", True),
                (2, "amount", "decimal(7,3)", "DECIMAL(7,3)", True),
            ]
            edge = await tx.fetchrow(
                """SELECT from_id,to_id,via_type,via_id FROM df.lineage_edges WHERE to_id=$1""",
                str(dataset_id),
            )
            assert edge is not None and dict(edge) == {
                "from_id": str(source),
                "to_id": str(dataset_id),
                "via_type": "upload",
                "via_id": str(version),
            }
            assert (
                await tx.fetchval("SELECT file_bytes_used FROM df.tenants WHERE id=$1", tenant)
                == len(data) + path.stat().st_size
            )
            assert (
                await tx.fetchval(
                    "SELECT count(*) FROM df.df_jobs WHERE kind='file_ingest' AND target_id=$1",
                    version,
                )
                == 2
            )

        graph = await LineageRead(db).graph(principal, parse_node(f"source:{source}"), "down", 2)
        assert len(graph.edges) == 1
        assert graph.edges[0].via.type == "upload" and graph.edges[0].via.id == version
        assert list((root / "tmp" / "worker" / str(tenant)).iterdir()) == []

        con = open_locked_snapshot(SnapshotSpec(root, root / "extensions", tenant))
        try:
            native = con.execute(
                "SELECT code,amount,typeof(amount) FROM read_parquet(?) ORDER BY code", [str(path)]
            ).fetchall()
        finally:
            con.close()
        assert native == [
            ("001", Decimal("1234.000"), "DECIMAL(7,3)"),
            ("002", Decimal("1.250"), "DECIMAL(7,3)"),
            ("003", Decimal("-0.005"), "DECIMAL(7,3)"),
        ]

    run(with_db(migrated_db, body))
