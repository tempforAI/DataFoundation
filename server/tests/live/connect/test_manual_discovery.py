"""Actual authenticated manual discovery, queue conflict, and worker publication."""

from __future__ import annotations

import asyncio
import base64
import json
from uuid import UUID

import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import postgres, service
from datafoundation.connect.discovery import register_discovery
from datafoundation.connect.discovery_routes import router
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.jobs.queue import claim
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.live.connect.test_postgres_probe import target  # noqa: F401
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant

pytestmark = pytest.mark.live


def _headers(token: str) -> dict[str, str]:
    return {
        "cookie": f"__Host-df_session={token}; __Host-df_csrf=synthetic",
        "x-csrf-token": "synthetic",
    }


@pytest.mark.security
@pytest.mark.req("06:C-07")
def test_manual_discovery_http_single_batch_permissions_and_reconcile(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],  # noqa: F811
    migrated_db: MetaDb,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, password, policy, _, _ = target
    monkeypatch.setattr(service, "pin_target", vars(postgres)["pin_target"])
    settings = load_settings(
        base_env(DF_MASTER_KEY=base64.b64encode(bytes(range(32))).decode()), Role.SERVER
    )

    async def body(db: Database) -> None:
        await initialize_source_epoch(db, settings.master_key)
        tenant, other = await new_tenant(db), await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        peer = await new_member(db, tenant)
        outsider = await new_member(db, other, identity="owner")
        for tid in (tenant, other):
            async with db.in_tenant(tid) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.feature_grants SET features=ARRAY['df.source.manage'] "
                "WHERE role_key='member'"
            )
        svc = service.SourceService(db, settings.master_key, policy)
        p = await resolve_session(db, owner.token)
        source = await svc.create(
            p, DatabaseSource("orders", "Orders", "postgresql", config), password
        )
        app = create_app(settings, db, StaticReadiness(), routers=(router,))
        path = f"/api/v1/sources/{source.id}/discover"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.example.test"
        ) as client:
            h = _headers(owner.token)
            no_probe = await client.post(path, headers=h)
            assert no_probe.status_code == 409
            assert no_probe.json()["error"]["code"] == "source_not_verified"
            for user in (peer, outsider):
                denied = await client.post(path, headers=_headers(user.token))
                assert (
                    denied.status_code == 404
                    and denied.json()["error"]["code"] == "source_not_found"
                )
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                    resource_ref,actions) VALUES($1,'member',$2,'source',$3,ARRAY['discover'])""",
                    tenant,
                    str(peer.user_id),
                    str(source.id),
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            denied = await client.post(path, headers=_headers(peer.token))
            assert (
                denied.status_code == 403 and denied.json()["error"]["code"] == "permission_denied"
            )
            csrf = await client.post(path, headers={"cookie": h["cookie"]})
            assert csrf.status_code == 403
            assert (await svc.test(p, source.id)).ok
            # Two real concurrent requests can only enqueue one running batch.
            one, two = await asyncio.gather(
                client.post(path, headers=h), client.post(path, headers=h)
            )
            accepted, conflict = (one, two) if one.status_code == 202 else (two, one)
            assert accepted.status_code == 202 and conflict.status_code == 409
            first = {key: UUID(value) for key, value in accepted.json().items()}
            assert conflict.json()["error"] == {
                "code": "discovery_in_progress",
                "message": "discovery_in_progress",
                "details": {"job_id": str(first["job_id"])},
            }
            async with db.in_tenant(tenant) as tx:
                job = await tx.fetchrow(
                    """SELECT target_id,kind,priority,requested_by,payload::text FROM df.df_jobs
                    WHERE id=$1""",
                    first["job_id"],
                )
                assert job is not None and job["target_id"] == source.id
                assert job["kind"] == "source_discovery" and job["priority"] == 10
                assert job["requested_by"] == owner.user_id
                assert json.loads(job["payload"]) == {
                    "discovery_id": str(first["discovery_id"]),
                    "config_version": 1,
                }
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.source_discoveries WHERE source_id=$1", source.id
                    )
                    == 1
                )
                req = await tx.fetchval(
                    "SELECT request_id FROM df.audit_log WHERE action='source.discover'"
                )
                assert str(req) == accepted.headers["X-Request-ID"]
            registry = Registry()
            register_discovery(registry, settings)
            entry = registry.get("source_discovery")
            assert entry is not None
            claimed_job = await claim(db, ("source_discovery",), 2, "manual-synthetic")
            assert claimed_job is not None and claimed_job.id == first["job_id"]
            assert await entry.handler(JobContext(db, claimed_job, SYSTEM_CLOCK)) == {
                "object_count": 1,
                "column_count": 3,
                "truncated": False,
            }
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """UPDATE df.df_jobs SET status='done',finished_at=clock_timestamp(),
                    locked_by='',locked_until=NULL WHERE id=$1""",
                    claimed_job.id,
                )
            second = await client.post(path, headers=h)
            assert second.status_code == 202
            second_job = UUID(second.json()["job_id"])
            second_batch = UUID(second.json()["discovery_id"])
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.df_jobs SET status='canceled',finished_at=clock_timestamp() "
                    "WHERE id=$1",
                    second_job,
                )
            third = await client.post(path, headers=h)
            assert third.status_code == 202 and third.json()["job_id"] != str(second_job)
            async with db.in_tenant(tenant) as tx:
                rows = await tx.fetch(
                    """SELECT id,seq,status,error_code FROM df.source_discoveries
                    WHERE source_id=$1 ORDER BY seq""",
                    source.id,
                )
                assert [(row["seq"], row["status"]) for row in rows] == [
                    (1, "succeeded"),
                    (2, "failed"),
                    (3, "running"),
                ]
                assert rows[1]["id"] == second_batch
                assert rows[1]["error_code"] == "discovery_job_incomplete"
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.audit_log WHERE action='source.discover'"
                    )
                    == 3
                )
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.source_objects WHERE discovery_id=$1",
                        first["discovery_id"],
                    )
                    == 1
                )
            async with db.in_tenant(other) as tx:
                assert await tx.fetchval("SELECT count(*) FROM df.source_discoveries") == 0
                assert await tx.fetchval("SELECT count(*) FROM df.df_jobs") == 0

    run(with_db(migrated_db, body))
