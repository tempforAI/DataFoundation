"""One ordinary synthetic CSV recovery and confirmed text landing journey.

Real ASGI, the original serial executor and a disposable metadata database are
used. This single case is not a browser, daemon, concurrency or full gate test.
"""

from __future__ import annotations

import hashlib
import json
import stat
from decimal import Decimal
from pathlib import Path
from typing import Any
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
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant


@pytest.mark.live
@pytest.mark.req("06:C-30")
def test_owner_csv_recovers_width_and_lands_confirmed_text(
    migrated_db: MetaDb, tmp_path: Path
) -> None:
    root = tmp_path.resolve()
    for relative in ("incoming", "files", "tmp/worker", "extensions"):
        (root / relative).mkdir(parents=True)
    loaded = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )
    settings = Settings(loaded.role, {**loaded.values, "DF_DATA_DIR": str(root)})
    records = "导出说明\nitem_day,amount\n2026/01/02,1000.125\n2026年1月3日,2000.500\n,0.000\n"
    data = records.encode()
    assert len(data) <= 256
    digest = hashlib.sha256(data).hexdigest()
    options = {
        "format": "csv",
        "encoding": "utf-8",
        "delimiter": ",",
        "skip_rows": 1,
        "header": True,
        "sheets": [],
    }
    stored_options = {
        "format_hint": "csv",
        "encoding": "utf-8",
        "delimiter": ",",
        "skip_rows": 1,
        "header": True,
        "sheets": [],
    }
    expected_sheets = [
        {
            "name": "CSV",
            "hidden": False,
            "selected": True,
            "rows": 3,
            "cols": 2,
            "columns": [
                {"name": "item_day", "type": "date", "logical_type": "date"},
                {"name": "amount", "type": "decimal", "logical_type": "decimal(7,3)"},
            ],
        }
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
                "UPDATE df.org_snapshots SET synced_at=clock_timestamp() WHERE tenant_id=$1", tenant
            )
            assert (
                await tx.fetchval("SELECT file_bytes_used FROM df.tenants WHERE id=$1", tenant) == 0
            )
        principal = await resolve_session(db, owner.token)
        assert principal.tenant_id == tenant and principal.user_id == owner.user_id
        assert principal.identity == "owner" and principal.has("df.source.manage")

        # Existing deployment-presence fixture, not a separate worker daemon.
        worker_id = "guided-file-fixture:1:abcd"
        async with db.platform() as tx:
            await tx.execute(
                """INSERT INTO df.df_worker_heartbeats
                    (worker_id,host,role,version,started_at,beat_at)
                    VALUES($1,'guided-file-fixture','worker','test',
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

        async def assert_terminal(
            job: UUID,
            version: UUID,
            phase: str,
            status: str,
            result: dict[str, int] | None,
        ) -> None:
            async with db.in_tenant(tenant) as tx:
                row = await tx.fetchrow(
                    """SELECT kind,target_id,requested_by,status,attempts,finished_at,locked_until,
                              payload->>'phase'=$2 AS expected_phase,
                              result IS NOT DISTINCT FROM $3::jsonb AS expected_result,
                              last_error=$4 AS expected_error
                       FROM df.df_jobs WHERE id=$1""",
                    job,
                    phase,
                    json.dumps(result) if result is not None else None,
                    "file_parse_failed" if status == "failed" else "",
                )
                assert row is not None
                assert row["kind"] == "file_ingest" and row["target_id"] == version
                assert row["requested_by"] == owner.user_id
                assert row["status"] == status and row["attempts"] == 1
                assert row["finished_at"] is not None and row["locked_until"] is None
                assert row["expected_phase"] is True
                assert row["expected_result"] is True
                assert row["expected_error"] is True

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as client:
            created = await client.post(
                "/api/v1/sources",
                headers=headers,
                json={"key": "guided_csv", "name": "Guided CSV", "type": "file", "config": {}},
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
                    "file": ("guided.csv", data, "text/csv"),
                    "options": (None, json.dumps(options)),
                },
            )
            assert uploaded.status_code == 202
            version = UUID(uploaded.json()["file_version_id"])
            p0 = UUID(uploaded.json()["job_id"])
            version_path = f"/api/v1/file-versions/{version}"
            original = root / "incoming" / str(tenant) / f"{version}.upload"
            original_stat = original.stat()
            destination = root / "files" / str(tenant) / str(source) / str(version)

            def assert_original() -> None:
                current = original.stat()
                assert (
                    current.st_dev,
                    current.st_ino,
                    current.st_mode,
                    current.st_size,
                    current.st_mtime_ns,
                ) == (
                    original_stat.st_dev,
                    original_stat.st_ino,
                    original_stat.st_mode,
                    original_stat.st_size,
                    original_stat.st_mtime_ns,
                )
                assert original.read_bytes() == data
                assert list(original.parent.iterdir()) == [original]
                assert list((root / "tmp" / "worker" / str(tenant)).iterdir()) == []
                assert list((root / "extensions").iterdir()) == []

            async def get_version() -> dict[str, Any]:
                response = await client.get(version_path, headers=headers)
                assert response.status_code == 200
                row: dict[str, Any] = response.json()
                assert row["id"] == str(version) and row["source_id"] == str(source)
                assert row["size_bytes"] == len(data) and row["sha256"] == digest
                assert row["file_name"] == "guided.csv" and row["original_deleted_at"] is None
                return row

            async def assert_unpublished() -> None:
                async with db.in_tenant(tenant) as tx:
                    assert (
                        await tx.fetchval(
                            "SELECT count(*) FROM df.datasets "
                            "WHERE space='raw' AND name='guided_text'"
                        )
                        == 0
                    )
                    assert await tx.fetchval(
                        "SELECT file_bytes_used FROM df.tenants WHERE id=$1", tenant
                    ) == len(data)
                assert not destination.exists()
                assert list((root / "files" / str(tenant)).rglob("*.parquet")) == []

            def assert_ready(row: dict[str, Any], job: UUID) -> None:
                assert row["job_id"] == str(job) and row["status"] == "ready"
                assert row["format"] == "csv" and row["encoding"] == "utf-8"
                assert row["encoding_confidence"] is None and row["parsed_at"] is not None
                assert row["error_code"] == "" and row["error_details"] is None
                assert row["options"] == stored_options and row["sheets"] == expected_sheets

            # P0: the original upload really identifies a usable CSV before editing options.
            row = await get_version()
            assert row["job_id"] == str(p0) and row["status"] == "uploaded"
            assert row["options"] == stored_options
            await executor.run_until_idle()
            assert executor.running_jobs == 0
            await assert_terminal(
                p0, version, "parse", "done", {"sheet_count": 1, "selected_count": 1}
            )
            row = await get_version()
            assert_ready(row, p0)
            await assert_unpublished()
            assert_original()

            # P1: one explicit option change genuinely makes the first record too narrow.
            wrong_options = {**options, "skip_rows": 0}
            reparsed = await client.post(
                f"{version_path}/reparse", headers=headers, json={"options": wrong_options}
            )
            assert reparsed.status_code == 202
            p1 = UUID(reparsed.json()["job_id"])
            assert p1 != p0
            row = await get_version()
            assert row["job_id"] == str(p1) and row["status"] == "uploaded"
            assert row["options"] == {**stored_options, "skip_rows": 0}
            assert row["error_code"] == "" and row["error_details"] is None
            await executor.run_until_idle()
            assert executor.running_jobs == 0
            await assert_terminal(p1, version, "parse", "failed", None)
            row = await get_version()
            assert row["job_id"] == str(p1) and row["status"] == "failed"
            assert row["format"] == "csv" and row["encoding"] == "utf-8"
            assert row["sheets"] == expected_sheets and row["parsed_at"] is not None
            assert row["error_code"] == "file_parse_failed"
            assert row["error_details"] == {"csv_parse_reason": "inconsistent_columns"}
            async with db.in_tenant(tenant) as tx:
                expected_marker = {
                    "_df_csv_parse_reason": {
                        "job_id": str(p1),
                        "reason": "inconsistent_columns",
                    }
                }
                stored = await tx.fetchrow(
                    "SELECT job_id,error_details=$2::jsonb AS expected_marker "
                    "FROM df.file_versions WHERE id=$1",
                    version,
                    json.dumps(expected_marker),
                )
                assert stored is not None and stored["job_id"] == p1
                assert stored["expected_marker"] is True
            await assert_unpublished()
            assert_original()

            # P2: a second explicit request restores the exact prior six options.
            restored = await client.post(
                f"{version_path}/reparse", headers=headers, json={"options": options}
            )
            assert restored.status_code == 202
            p2 = UUID(restored.json()["job_id"])
            assert len({p0, p1, p2}) == 3
            row = await get_version()
            assert row["job_id"] == str(p2) and row["status"] == "uploaded"
            assert row["options"] == stored_options
            assert row["error_code"] == "" and row["error_details"] is None
            async with db.in_tenant(tenant) as tx:
                stored = await tx.fetchrow(
                    "SELECT job_id,error_details IS NULL AS cleared "
                    "FROM df.file_versions WHERE id=$1",
                    version,
                )
                assert stored is not None and stored["job_id"] == p2
                assert stored["cleared"] is True
            await executor.run_until_idle()
            assert executor.running_jobs == 0
            await assert_terminal(
                p2, version, "parse", "done", {"sheet_count": 1, "selected_count": 1}
            )
            assert_ready(await get_version(), p2)
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT error_details IS NULL FROM df.file_versions WHERE id=$1", version
                    )
                    is True
                )
            await assert_unpublished()
            assert_original()

            # L: the actual completed P2 job, not an older preview, confirms one text column.
            queued = await client.post(
                f"{version_path}/land",
                headers=headers,
                json={
                    "expected_preview_job_id": str(p2),
                    "sheets": [
                        {
                            "name": "CSV",
                            "table_name": "guided_text",
                            "column_overrides": {"item_day": {"type": "string"}},
                        }
                    ],
                    "write_mode": "replace",
                },
            )
            assert queued.status_code == 202
            landed = UUID(queued.json()["job_id"])
            assert len({p0, p1, p2, landed}) == 4
            async with db.in_tenant(tenant) as tx:
                expected_payload = {
                    "phase": "land",
                    "actor_id": str(owner.user_id),
                    "selections": [
                        {
                            "name": "guided_text",
                            "sheet": None,
                            "text_override": {
                                "ordinal": 1,
                                "name": "item_day",
                                "logical_type": "date",
                            },
                        }
                    ],
                }
                same_payload = await tx.fetchval(
                    "SELECT payload=$2::jsonb FROM df.df_jobs WHERE id=$1",
                    landed,
                    json.dumps(expected_payload),
                )
                assert same_payload is True
            await executor.run_until_idle()
            assert executor.running_jobs == 0
            await assert_terminal(
                landed, version, "land", "done", {"dataset_count": 1, "row_count": 3}
            )
            final = await get_version()
            assert final["job_id"] == str(landed) and final["status"] == "ready"
            assert final["error_code"] == "" and final["error_details"] is None

        relative = f"files/{tenant}/{source}/{version}/guided_text.parquet"
        path = root / relative
        assert path.is_file() and stat.S_IMODE(path.stat().st_mode) == 0o400
        assert list(destination.iterdir()) == [path]
        assert list((root / "files" / str(tenant)).rglob("*.parquet")) == [path]
        async with db.in_tenant(tenant) as tx:
            dataset = await tx.fetchrow(
                """SELECT id,kind,storage,origin,physical=$1::jsonb AS same_physical,
                          owner_id,created_by,row_estimate FROM df.datasets
                   WHERE space='raw' AND name='guided_text'""",
                json.dumps({"file_version_id": str(version), "path": relative}),
            )
            assert dataset is not None
            assert (dataset["kind"], dataset["storage"], dataset["origin"]) == (
                "lake",
                "file_snapshot",
                "upload",
            )
            assert dataset["owner_id"] == dataset["created_by"] == owner.user_id
            assert dataset["row_estimate"] == 3
            assert dataset["same_physical"] is True
            dataset_id = dataset["id"]
            columns = await tx.fetch(
                """SELECT ordinal,name,logical_type::text,engine_type,sensitivity_pending
                   FROM df.dataset_columns WHERE dataset_id=$1 ORDER BY ordinal""",
                dataset_id,
            )
            assert [
                (
                    column["ordinal"],
                    column["name"],
                    column["logical_type"],
                    column["engine_type"],
                    column["sensitivity_pending"],
                )
                for column in columns
            ] == [
                (1, "item_day", "string", "VARCHAR", True),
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
            jobs = await tx.fetch(
                """SELECT id,status,attempts FROM df.df_jobs
                   WHERE kind='file_ingest' AND target_id=$1""",
                version,
            )
            assert {job["id"] for job in jobs} == {p0, p1, p2, landed}
            assert all(job["attempts"] == 1 for job in jobs)
            assert {job["id"] for job in jobs if job["status"] == "failed"} == {p1}
            assert {job["id"] for job in jobs if job["status"] == "done"} == {p0, p2, landed}

        connection = open_locked_snapshot(SnapshotSpec(root, root / "extensions", tenant))
        try:
            native = connection.execute(
                "SELECT item_day,amount,typeof(item_day),typeof(amount) "
                "FROM read_parquet(?) ORDER BY amount",
                [str(path)],
            ).fetchall()
        finally:
            connection.close()
        assert native == [
            (None, Decimal("0.000"), "VARCHAR", "DECIMAL(7,3)"),
            ("2026/01/02", Decimal("1000.125"), "VARCHAR", "DECIMAL(7,3)"),
            ("2026年1月3日", Decimal("2000.500"), "VARCHAR", "DECIMAL(7,3)"),
        ]
        assert_original()

    run(with_db(migrated_db, body))
