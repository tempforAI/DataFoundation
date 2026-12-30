"""One owner CSV label/catalog journey, not full CSV or catalog acceptance."""

from __future__ import annotations

import hashlib
import json
import stat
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
from datafoundation.connect.http.dataset_routes import router as dataset_details
from datafoundation.engine.factory import SnapshotSpec, open_locked_snapshot
from datafoundation.jobs.executor import Executor
from datafoundation.jobs.registry import Registry
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant


def _identity(path: Path) -> tuple[int, int, int, int, int]:
    value = path.stat()
    return value.st_dev, value.st_ino, value.st_mode, value.st_size, value.st_mtime_ns


@pytest.mark.live
@pytest.mark.req("06:C-30")
def test_owner_csv_first_landing_returns_original_column_labels(
    migrated_db: MetaDb, tmp_path: Path
) -> None:
    root = tmp_path.resolve()
    for relative in ("incoming", "files", "tmp/worker", "extensions"):
        (root / relative).mkdir(parents=True)
    loaded = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )
    settings = Settings(loaded.role, {**loaded.values, "DF_DATA_DIR": str(root)})
    data = "CustomerCode,客户名称,amount\n001,茶,1.250\n002,米,-0.005\n003,豆,1234\n".encode()
    assert 0 < len(data) <= 1024
    digest = hashlib.sha256(data).hexdigest()
    # Independent documented, non-secret naming digest; not a product helper.
    chinese = "f_" + hashlib.sha1("客户名称".encode(), usedforsecurity=False).hexdigest()[:8]
    expected_columns = [
        (1, "customer_code", "CustomerCode", "string", "VARCHAR"),
        (2, chinese, "客户名称", "string", "VARCHAR"),
        (3, "amount", "amount", "decimal(7,3)", "DECIMAL(7,3)"),
    ]

    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp() "
                "WHERE id=$1",
                tenant,
            )
            await tx.execute(
                "UPDATE df.org_snapshots SET synced_at=clock_timestamp() WHERE tenant_id=$1",
                tenant,
            )
            assert (
                await tx.fetchval("SELECT file_bytes_used FROM df.tenants WHERE id=$1", tenant) == 0
            )
        principal = await resolve_session(db, owner.token)
        assert principal.tenant_id == tenant and principal.user_id == owner.user_id
        assert principal.identity == "owner" and principal.has("df.source.manage")

        # Existing synthetic presence fixture; both jobs run in this process.
        worker_id = "csv-label-fixture:1:abcd"
        async with db.platform() as tx:
            await tx.execute(
                """INSERT INTO df.df_worker_heartbeats
                    (worker_id,host,role,version,started_at,beat_at)
                    VALUES($1,'csv-label-fixture','worker','test',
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
            settings,
            db,
            StaticReadiness(),
            routers=[source_routes.router, routes.router, dataset_details],
        )
        headers = {
            "cookie": f"__Host-df_session={owner.token}; __Host-df_csrf=fixture",
            "x-csrf-token": "fixture",
        }

        async def assert_done(job: UUID, version: UUID, expected: dict[str, int]) -> None:
            async with db.in_tenant(tenant) as tx:
                row = await tx.fetchrow(
                    """SELECT kind,target_id,requested_by,status,attempts,finished_at,locked_until,
                              result IS NOT DISTINCT FROM $3::jsonb AS expected_result
                       FROM df.df_jobs WHERE tenant_id=$1 AND id=$2""",
                    tenant,
                    job,
                    json.dumps(expected),
                )
                assert row is not None
                assert row["kind"] == "file_ingest" and row["target_id"] == version
                assert row["requested_by"] == owner.user_id
                assert row["status"] == "done" and row["attempts"] == 1
                assert row["finished_at"] is not None and row["locked_until"] is None
                assert row["expected_result"] is True

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as client:
            created = await client.post(
                "/api/v1/sources",
                headers=headers,
                json={"key": "csv_labels", "name": "CSV labels", "type": "file", "config": {}},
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
                    "file": ("labels.csv", data, "text/csv"),
                    "options": (
                        None,
                        json.dumps(
                            {
                                "format": "csv",
                                "encoding": "utf-8",
                                "delimiter": ",",
                                "header": "true",
                            }
                        ),
                    ),
                },
            )
            assert uploaded.status_code == 202
            assert set(uploaded.json()) == {"file_version_id", "job_id"}
            version = UUID(uploaded.json()["file_version_id"])
            parse_job = UUID(uploaded.json()["job_id"])
            version_path = f"/api/v1/file-versions/{version}"
            original = root / "incoming" / str(tenant) / f"{version}.upload"
            assert original.is_file() and not original.is_symlink()
            original_identity = _identity(original)
            assert original.read_bytes() == data

            await executor.run_until_idle()
            assert executor.running_jobs == 0
            await assert_done(parse_job, version, {"sheet_count": 1, "selected_count": 1})
            preview = await client.get(version_path, headers=headers)
            assert preview.status_code == 200
            row = preview.json()
            assert row["id"] == str(version) and row["source_id"] == str(source)
            assert row["format"] == "csv" and row["status"] == "ready"
            assert row["job_id"] == str(parse_job) and row["parsed_at"] is not None
            assert row["size_bytes"] == len(data) and row["sha256"] == digest
            assert row["file_name"] == "labels.csv" and row["original_deleted_at"] is None
            assert row["options"] == {
                "format_hint": "csv",
                "encoding": "utf-8",
                "delimiter": ",",
                "skip_rows": 0,
                "header": True,
                "sheets": [],
            }
            assert row["sheets"] == [
                {
                    "name": "CSV",
                    "hidden": False,
                    "selected": True,
                    "rows": 3,
                    "cols": 3,
                    "columns": [
                        {"name": "customer_code", "type": "string", "logical_type": "string"},
                        {"name": chinese, "type": "string", "logical_type": "string"},
                        {"name": "amount", "type": "decimal", "logical_type": "decimal(7,3)"},
                    ],
                }
            ]
            assert all(
                set(column) == {"name", "type", "logical_type"}
                for column in row["sheets"][0]["columns"]
            )
            # Ready preview is not first landing or catalog registration.
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval(
                        """SELECT count(*) FROM df.datasets WHERE tenant_id=$1
                           AND space='raw' AND name='header_labels'""",
                        tenant,
                    )
                    == 0
                )
                assert await tx.fetchval(
                    "SELECT file_bytes_used FROM df.tenants WHERE id=$1", tenant
                ) == len(data)
            assert list((root / "files" / str(tenant)).iterdir()) == []

            queued = await client.post(
                f"{version_path}/land",
                headers=headers,
                json={"sheets": [{"name": "CSV", "table_name": "header_labels"}]},
            )
            assert queued.status_code == 202 and set(queued.json()) == {"job_id"}
            land_job = UUID(queued.json()["job_id"])
            assert land_job != parse_job
            await executor.run_until_idle()
            assert executor.running_jobs == 0
            await assert_done(land_job, version, {"dataset_count": 1, "row_count": 3})

            relative = f"files/{tenant}/{source}/{version}/header_labels.parquet"
            path = root / relative
            assert path.is_file() and not path.is_symlink()
            assert stat.S_IMODE(path.stat().st_mode) == 0o400
            snapshot_identity = _identity(path)
            snapshot_digest = hashlib.sha256(path.read_bytes()).hexdigest()
            async with db.in_tenant(tenant) as tx:
                # This upload's real committed ID, never inferred from the job.
                datasets = await tx.fetch(
                    """SELECT d.id,d.kind,d.storage,d.origin,d.owner_id,d.created_by,d.row_estimate,
                              f.job_id,f.status,d.physical IS NOT DISTINCT FROM $6::jsonb
                                AS expected_physical
                       FROM df.datasets d JOIN df.file_versions f
                         ON f.tenant_id=d.tenant_id AND f.id::text=d.physical->>'file_version_id'
                       WHERE d.tenant_id=$1 AND d.owner_id=$2 AND d.created_by=$2
                         AND d.space='raw' AND d.name='header_labels'
                         AND f.id=$3 AND f.source_id=$4 AND f.uploaded_by=$2
                         AND d.physical->>'path'=$5""",
                    tenant,
                    owner.user_id,
                    version,
                    source,
                    relative,
                    json.dumps({"file_version_id": str(version), "path": relative}),
                )
                assert len(datasets) == 1
                dataset = datasets[0]
                dataset_id = dataset["id"]
                assert isinstance(dataset_id, UUID)
                assert (dataset["kind"], dataset["storage"], dataset["origin"]) == (
                    "lake",
                    "file_snapshot",
                    "upload",
                )
                assert dataset["owner_id"] == dataset["created_by"] == owner.user_id
                assert dataset["row_estimate"] == 3
                assert dataset["job_id"] == land_job and dataset["status"] == "ready"
                assert dataset["expected_physical"] is True
                columns = await tx.fetch(
                    """SELECT id,ordinal,name,label,logical_type::text,engine_type,
                              sensitivity_pending FROM df.dataset_columns
                       WHERE tenant_id=$1 AND dataset_id=$2 ORDER BY ordinal""",
                    tenant,
                    dataset_id,
                )
                assert [
                    (c["ordinal"], c["name"], c["label"], c["logical_type"], c["engine_type"])
                    for c in columns
                ] == expected_columns
                assert all(c["sensitivity_pending"] is True for c in columns)
                assert await tx.fetchval(
                    """SELECT EXISTS(SELECT 1 FROM df.lineage_edges
                       WHERE tenant_id=$1 AND from_type='source' AND from_id=$2
                         AND to_type='dataset' AND to_id=$3 AND via_type='upload' AND via_id=$4)""",
                    tenant,
                    str(source),
                    str(dataset_id),
                    str(version),
                )
                assert (
                    await tx.fetchval("SELECT file_bytes_used FROM df.tenants WHERE id=$1", tenant)
                    == len(data) + path.stat().st_size
                )
                assert (
                    await tx.fetchval(
                        """SELECT count(*) FROM df.df_jobs WHERE tenant_id=$1
                           AND kind='file_ingest' AND target_id=$2""",
                        tenant,
                        version,
                    )
                    == 2
                )

            # The existing discover-authorized route, without grants or PATCH.
            detail = await client.get(f"/api/v1/datasets/{dataset_id}", headers=headers)
            assert detail.status_code == 200
            value = detail.json()
            assert value["id"] == str(dataset_id)
            assert value["full_name"] == "raw.header_labels"
            assert (value["kind"], value["storage"], value["origin"]) == (
                "lake",
                "file_snapshot",
                "upload",
            )
            assert value["owner"]["id"] == str(owner.user_id)
            assert "discover" in value["my_actions"]
            assert [c["id"] for c in value["columns"]] == [str(c["id"]) for c in columns]
            assert [
                (c["name"], c["label"], c["logical_type"], c["engine_type"])
                for c in value["columns"]
            ] == [expected[1:] for expected in expected_columns]
            assert all(
                c["sensitivity_pending"] is True
                and c["my_rule"] == "visible"
                and c["removed"] is False
                and c["is_system"] is False
                for c in value["columns"]
            )

        con = open_locked_snapshot(SnapshotSpec(root, root / "extensions", tenant))
        try:
            cursor = con.execute("SELECT * FROM read_parquet(?) ORDER BY 1", [str(path)])
            physical = [(c[0], str(c[1])) for c in cursor.description or []]
            native = cursor.fetchall()
        finally:
            con.close()
        assert physical == [
            ("customer_code", "VARCHAR"),
            (chinese, "VARCHAR"),
            ("amount", "DECIMAL(7,3)"),
        ]
        assert native == [
            ("001", "茶", Decimal("1.250")),
            ("002", "米", Decimal("-0.005")),
            ("003", "豆", Decimal("1234.000")),
        ]
        assert _identity(path) == snapshot_identity
        assert hashlib.sha256(path.read_bytes()).hexdigest() == snapshot_digest
        assert _identity(original) == original_identity
        assert original.read_bytes() == data
        assert hashlib.sha256(original.read_bytes()).hexdigest() == digest
        assert list(original.parent.iterdir()) == [original]
        assert list((root / "files" / str(tenant)).rglob("*.parquet")) == [path]
        assert not any(
            candidate.name.startswith(".land-") for candidate in path.parent.parent.iterdir()
        )
        assert list((root / "tmp" / "worker" / str(tenant)).iterdir()) == []
        assert list((root / "extensions").iterdir()) == []

    run(with_db(migrated_db, body))
