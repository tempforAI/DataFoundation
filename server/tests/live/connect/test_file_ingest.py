from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import pytest

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, Settings, load_settings
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.files.preflight import FileFailure
from datafoundation.connect.files.service import FileService, UploadOptions
from datafoundation.connect.files.snapshot import Selection
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.service import SourceService
from datafoundation.jobs import runtime
from datafoundation.jobs.queue import claim, finish
from datafoundation.jobs.registry import JobContext
from datafoundation.jobs.runtime import build_registry
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.support.env import base_env, random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant


async def chunks(data: bytes) -> AsyncIterator[bytes]:
    yield data[:2]
    yield data[2:]


@pytest.mark.live
@pytest.mark.security
@pytest.mark.req("06:C-30")
@pytest.mark.req("08:S-10")
def test_real_upload_worker_preview_rls_and_quota(
    migrated_db: MetaDb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    for rel in ("incoming", "files", "tmp/worker", "extensions"):
        (root / rel).mkdir(parents=True)

    monkeypatch.setattr(runtime, "EXTENSION_DIR", root / "extensions")

    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        user = await new_member(db, tenant, identity="owner")
        principal = await resolve_session(db, user.token)
        other = await new_tenant(db)
        outsider = await new_member(db, other, identity="owner")
        wrong = await resolve_session(db, outsider.token)
        for t in (tenant, other):
            async with db.in_tenant(t) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp() "
                    "WHERE id=$1",
                    t,
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        source = uuid4()
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.sources(id,tenant_id,key,name,type,max_concurrency,owner_id)
                    VALUES($1,$2,'samples','Sample','file',1,$3)""",
                source,
                tenant,
                user.user_id,
            )
        service = FileService(
            db, SourceService(db, Secret(random_key()), EgressPolicy("single")), root, tier=1
        )
        data = b"code,amount\n001,1.25\n002,2\n"
        with pytest.raises(FileFailure, match="worker_required"):
            await service.upload(principal, source, "file.csv", chunks(data))
        async with db.platform() as tx:
            await tx.execute(
                """INSERT INTO df.df_worker_heartbeats
                    (worker_id,host,role,version,started_at,beat_at)
                    VALUES('test-embedded','fixture','embedded','test',clock_timestamp(),clock_timestamp())"""
            )
        with pytest.raises(FileFailure, match="worker_required"):
            await service.upload(principal, source, "file.csv", chunks(data))
        async with db.platform() as tx:
            await tx.execute(
                """INSERT INTO df.df_worker_heartbeats
                    (worker_id,host,role,version,started_at,beat_at)
                    VALUES('test-worker','fixture','worker','test',clock_timestamp(),clock_timestamp())"""
            )
        with pytest.raises(SourceConflict):
            await service.upload(wrong, source, "other.csv", chunks(data))
        async with db.in_tenant(tenant) as tx:
            await tx.execute("UPDATE df.tenants SET file_quota_bytes=1 WHERE id=$1", tenant)
        with pytest.raises(FileFailure, match="lake_quota_exceeded"):
            await service.upload(principal, source, "file.csv", chunks(data))
        assert list((root / "incoming" / str(tenant)).iterdir()) == []
        async with db.in_tenant(tenant) as tx:
            await tx.execute("UPDATE df.tenants SET file_quota_bytes=100000 WHERE id=$1", tenant)
        version = await service.upload(principal, source, "../../file.csv", chunks(data))
        async with db.in_tenant(tenant) as tx:
            row = await tx.fetchrow(
                "SELECT file_name,status,size_bytes FROM df.file_versions WHERE id=$1", version
            )
            assert (
                row is not None and row["status"] == "uploaded" and row["size_bytes"] == len(data)
            )
            assert "/" not in row["file_name"]
        async with db.in_tenant(other) as tx:
            assert (
                await tx.fetchval("SELECT count(*) FROM df.file_versions WHERE id=$1", version) == 0
            )
        with pytest.raises(FileFailure, match="file_version_not_ready"):
            await service.land(principal, version, (Selection("selected"),))
        loaded = load_settings(
            base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.WORKER
        )
        cfg = Settings(loaded.role, {**loaded.values, "DF_DATA_DIR": str(root)})
        registry = build_registry(cfg)
        assert "file_ingest" not in registry.claimable(embedded=True)
        assert "source_discovery" in registry.claimable(embedded=True)
        job = await claim(db, ("file_ingest",), 2, "test-worker")
        assert job and job.target_id == version
        entry = registry.get("file_ingest")
        assert entry
        ctx = JobContext(db, job, SYSTEM_CLOCK)
        result = await entry.handler(ctx)
        assert result == {"sheet_count": 1, "selected_count": 1}
        async with db.in_tenant(tenant) as tx:
            assert await finish(tx, job, "done", result=result)
            row = await tx.fetchrow(
                "SELECT status,format,encoding,sheets::text FROM df.file_versions WHERE id=$1",
                version,
            )
            assert row is not None and row["status"] == "ready" and row["format"] == "csv"
            sheet = json.loads(row["sheets"])[0]
            assert sheet["rows"] == 2 and sheet["columns"][0]["type"] == "string"
            assert await tx.fetchval(
                "SELECT file_bytes_used FROM df.tenants WHERE id=$1", tenant
            ) == len(data)
        # No Parquet is created before explicit landing confirmation.
        assert list((root / "files" / str(tenant)).iterdir()) == []
        landing_job = await service.land(principal, version, (Selection("selected"),))
        with pytest.raises(FileFailure, match="file_version_not_ready"):
            await service.reparse(principal, version, UploadOptions(delimiter=";"))
        actual = await claim(db, ("file_ingest",), 2, "test-worker")
        assert actual and actual.id == landing_job
        landed = await entry.handler(JobContext(db, actual, SYSTEM_CLOCK))
        assert landed == {"dataset_count": 1, "row_count": 2}
        async with db.in_tenant(tenant) as tx:
            assert await finish(tx, actual, "done", result=landed)
            dataset = await tx.fetchrow(
                "SELECT id,storage,physical::text FROM df.datasets WHERE name='selected'"
            )
            assert dataset is not None and dataset["storage"] == "file_snapshot"
            path = root / json.loads(dataset["physical"])["path"]
            assert path.read_bytes()[:4] == b"PAR1"
            assert (
                await tx.fetchval(
                    "SELECT count(*) FROM df.dataset_columns WHERE dataset_id=$1", dataset["id"]
                )
                == 2
            )
        async with db.in_tenant(other) as tx:
            assert await tx.fetchval("SELECT count(*) FROM df.datasets WHERE name='selected'") == 0
        new_job = await service.reparse(principal, version, UploadOptions(delimiter=";"))
        assert new_job != job.id
        async with db.in_tenant(tenant) as tx:
            assert (
                await tx.fetchval("SELECT status FROM df.file_versions WHERE id=$1", version)
                == "uploaded"
            )

    run(with_db(migrated_db, body))
