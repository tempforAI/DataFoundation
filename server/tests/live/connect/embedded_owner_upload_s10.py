"""One isolated S-10 embedded/no-worker owner journey, not all G1-08 or C-30."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.config import Role, Settings, load_settings
from datafoundation.connect import source_routes
from datafoundation.connect.files import routes
from datafoundation.entrypoints import start_embedded
from datafoundation.jobs import queue
from datafoundation.jobs.kinds import PRIORITY_MAINTENANCE, PRIORITY_MANUAL
from datafoundation.startup import Booted
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant


def _directories_only(root: Path) -> tuple[str, ...]:
    paths = list(root.rglob("*"))
    assert all(path.is_dir() and not path.is_symlink() for path in paths)
    return tuple(sorted(str(path.relative_to(root)) for path in paths))


@pytest.mark.live
@pytest.mark.req("08:S-10")
@pytest.mark.req("06:C-30")
def test_owner_upload_rejected_while_embedded_only(migrated_db: MetaDb, tmp_path: Path) -> None:
    # The reviewed runner creates an exclusive container before MetaCluster creates
    # its cluster-level roles. These fixture checks do not substitute for that guard.
    app_host = urlsplit(migrated_db.app_dsn).hostname
    owner_host = urlsplit(migrated_db.owner_dsn).hostname
    app_port = urlsplit(migrated_db.app_dsn).port
    owner_port = urlsplit(migrated_db.owner_dsn).port
    app_path = urlsplit(migrated_db.app_dsn).path
    owner_path = urlsplit(migrated_db.owner_dsn).path
    assert app_host == owner_host == "127.0.0.1"
    assert app_port == owner_port and app_port is not None
    assert app_path == owner_path == f"/{migrated_db.name}"
    assert migrated_db.name.startswith("p103_") and len(migrated_db.name) == 17

    root = tmp_path.resolve()
    for relative in ("incoming", "files", "tmp/worker", "extensions"):
        (root / relative).mkdir(parents=True)
    before_paths = _directories_only(root)
    loaded = load_settings(
        base_env(
            db_url=migrated_db.app_dsn,
            admin_url=migrated_db.owner_dsn,
            DF_JOBS_EMBEDDED="true",
        ),
        Role.SERVER,
    )
    settings = Settings(loaded.role, {**loaded.values, "DF_DATA_DIR": str(root)})
    assert settings.role is Role.SERVER and settings.tier == 1 and settings.jobs_embedded
    assert Path(settings.data_dir) == root
    data = b"code,amount\n001,1.250\n"
    assert 0 < len(data) <= 1024

    async def body(db: Database) -> None:
        async with db.platform() as tx:
            assert await tx.fetchval("SELECT count(*) FROM df.df_worker_heartbeats") == 0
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
        principal = await resolve_session(db, owner.token)
        assert principal.tenant_id == tenant and principal.user_id == owner.user_id
        assert principal.identity == "owner" and principal.has("df.source.manage")

        app = create_app(
            settings, db, StaticReadiness(), routers=[source_routes.router, routes.router]
        )
        headers = {
            "cookie": f"__Host-df_session={owner.token}; __Host-df_csrf=fixture",
            "x-csrf-token": "fixture",
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as client:
            # prepare_upload checks workers first; this actual owner/source 201
            # independently establishes the ordinary request's legitimate context.
            created = await client.post(
                "/api/v1/sources",
                headers=headers,
                json={"key": "s10_samples", "name": "S10 Sample", "type": "file", "config": {}},
            )
            assert created.status_code == 201
            source_body = created.json()
            assert source_body["type"] == "file" and source_body["lifecycle"] == "draft"
            assert set(source_body["my_actions"]) == {"discover", "manage"}
            source = UUID(source_body["id"])

            # This due queue fixture is not evidence of a successful HTTP upload.
            sentinel_target = uuid4()
            sentinel_key = f"c55:s10:file:{tenant}"
            cleanup_key = f"c55:s10:cleanup:{tenant}"
            async with db.in_tenant(tenant) as tx:
                source_matches = await tx.fetchval(
                    "SELECT count(*) FROM df.sources WHERE tenant_id=$1 AND id=$2 "
                    "AND owner_id=$3 AND created_by=$3 AND type='file' AND lifecycle='draft'",
                    tenant,
                    source,
                    owner.user_id,
                )
                assert source_matches == 1
                due_at = await tx.fetchval("SELECT clock_timestamp() - interval '1 second'")
                sentinel = await queue.enqueue(
                    tx,
                    tenant_id=tenant,
                    kind="file_ingest",
                    target_id=sentinel_target,
                    idempotency_key=sentinel_key,
                    payload={"phase": "parse"},
                    run_at=due_at,
                    priority=PRIORITY_MANUAL,
                    requested_by=owner.user_id,
                )
                cleanup = await queue.enqueue(
                    tx,
                    tenant_id=tenant,
                    kind="retention_cleanup",
                    idempotency_key=cleanup_key,
                    run_at=due_at,
                    priority=PRIORITY_MAINTENANCE,
                )
                assert sentinel is not None and cleanup is not None and sentinel != cleanup

            async def assert_no_upload() -> None:
                async with db.in_tenant(tenant) as tx:
                    row = await tx.fetchrow(
                        """SELECT kind,target_id,requested_by,status,attempts,priority,
                                  locked_by,locked_until,started_at,finished_at,
                                  run_at <= clock_timestamp() AS due
                           FROM df.df_jobs WHERE id=$1 AND idempotency_key=$2 AND tenant_id=$3""",
                        sentinel,
                        sentinel_key,
                        tenant,
                    )
                    assert row is not None
                    assert row["kind"] == "file_ingest" and row["target_id"] == sentinel_target
                    assert row["requested_by"] == owner.user_id and row["due"] is True
                    assert (row["status"], row["attempts"], row["priority"]) == (
                        "pending",
                        0,
                        PRIORITY_MANUAL,
                    )
                    assert row["locked_by"] == "" and row["locked_until"] is None
                    assert row["started_at"] is None and row["finished_at"] is None
                    file_jobs = await tx.fetchval(
                        "SELECT count(*) FROM df.df_jobs WHERE tenant_id=$1 AND kind='file_ingest'",
                        tenant,
                    )
                    assert file_jobs == 1
                    versions = await tx.fetchval(
                        "SELECT count(*) FROM df.file_versions WHERE tenant_id=$1 AND source_id=$2",
                        tenant,
                        source,
                    )
                    assert versions == 0
                    used = await tx.fetchval(
                        "SELECT file_bytes_used FROM df.tenants WHERE id=$1", tenant
                    )
                    assert used == 0
                assert _directories_only(root) == before_paths

            async def embedded_heartbeat() -> str:
                async with db.platform() as tx:
                    beat = await tx.fetchrow(
                        """SELECT count(*) AS total,
                                  count(*) FILTER (WHERE role='worker') AS workers,
                                  count(*) FILTER (WHERE role='embedded'
                                    AND beat_at > clock_timestamp() - interval '90 seconds'
                                    AND started_at <= beat_at
                                    AND beat_at <= clock_timestamp()) AS fresh_embedded,
                                  min(worker_id) FILTER (WHERE role='embedded') AS worker_id
                           FROM df.df_worker_heartbeats"""
                    )
                assert beat is not None
                assert (beat["total"], beat["workers"], beat["fresh_embedded"]) == (1, 0, 1)
                worker_id = beat["worker_id"]
                assert isinstance(worker_id, str) and worker_id
                return worker_id

            await assert_no_upload()
            booted = cast(Booted, SimpleNamespace(settings=settings, db=db))
            stop = asyncio.Event()
            embedded: asyncio.Task[None] | None = None
            try:
                # Real registration, recovery, heartbeat, executor and chores;
                # no replacement worker, synthetic heartbeat or disabled maintenance.
                embedded = start_embedded(booted, stop)
                assert embedded is not None
                async with asyncio.timeout(30):
                    while True:
                        if embedded.done():
                            await embedded
                            raise AssertionError("embedded runtime exited before the allowed task")
                        async with db.in_tenant(tenant) as tx:
                            status = await tx.fetchval(
                                "SELECT status FROM df.df_jobs WHERE id=$1 AND tenant_id=$2",
                                cleanup,
                                tenant,
                            )
                        assert status not in ("failed", "canceled")
                        if status == "done":
                            break
                        await asyncio.sleep(0.05)

                worker_id = await embedded_heartbeat()
                async with db.in_tenant(tenant) as tx:
                    completed = await tx.fetchrow(
                        """SELECT kind,status,attempts,locked_by,locked_until,
                                  started_at IS NOT NULL AS started,
                                  finished_at IS NOT NULL AS finished,
                                  last_error='' AS no_error,
                                  result=$2::jsonb AS expected_result
                           FROM df.df_jobs WHERE id=$1 AND idempotency_key=$3 AND tenant_id=$4""",
                        cleanup,
                        json.dumps({"deleted": {}}),
                        cleanup_key,
                        tenant,
                    )
                    assert completed is not None
                    assert (completed["kind"], completed["status"], completed["attempts"]) == (
                        "retention_cleanup",
                        "done",
                        1,
                    )
                    assert completed["locked_by"] == worker_id
                    assert completed["locked_until"] is None
                    assert completed["started"] is True and completed["finished"] is True
                    assert completed["no_error"] is True and completed["expected_result"] is True
                await assert_no_upload()
                assert not embedded.done() and not stop.is_set()

                # Only this ordinary owner upload is rejected; periodic jobs may
                # legitimately be enqueued/executed in the same exclusive database.
                rejected = await client.post(
                    f"/api/v1/sources/{source}/files",
                    headers=headers,
                    files={
                        "file": ("s10_sample.csv", data, "text/csv"),
                        "options": (
                            None,
                            json.dumps({"format": "csv", "delimiter": ",", "header": "true"}),
                        ),
                    },
                )
                assert rejected.status_code == 409
                reply = rejected.json()
                assert set(reply) == {"error"} and reply["error"]["code"] == "worker_required"
                assert "file_version_id" not in reply and "job_id" not in reply
                assert await embedded_heartbeat() == worker_id
                assert not embedded.done() and not stop.is_set()
                await assert_no_upload()
            finally:
                stop.set()
                if embedded is not None:
                    await asyncio.wait_for(embedded, 40)
                async with db.platform() as tx:
                    assert await tx.fetchval("SELECT count(*) FROM df.df_worker_heartbeats") == 0
            await assert_no_upload()

    run(with_db(migrated_db, body))
