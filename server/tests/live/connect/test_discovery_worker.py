"""Actual native source and metadb discovery worker integration."""

from __future__ import annotations

import base64
import uuid
from typing import Any

import pytest

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, Settings
from datafoundation.connect import postgres, service
from datafoundation.connect.discovery import register_discovery
from datafoundation.connect.egress import EgressDenied, EgressPolicy
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.jobs.errors import JobFailed, JobNotNeeded, LeaseLost
from datafoundation.jobs.queue import claim, enqueue
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.live.connect.test_postgres_probe import target  # noqa: F401
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant

pytestmark = pytest.mark.live


@pytest.mark.security
@pytest.mark.req("06:C-05")
def test_worker_real_snapshot_failed_batch_and_lease(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],  # noqa: F811
    migrated_db: MetaDb,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, password, policy, _, _ = target
    monkeypatch.setattr(service, "pin_target", getattr(postgres, "pin_target"))  # noqa: B009
    master = Secret(base64.b64encode(bytes(range(32))).decode())
    settings = Settings(
        Role.SERVER,
        {
            "DF_DEPLOY_MODE": "single",
            "DF_DB_URL": Secret("postgresql://unit@meta.example:5432/unit"),
            "DF_DB_ADMIN_URL": Secret("postgresql://unit@meta-admin.example:5432/unit"),
            "DF_EGRESS_ALLOW": (),
            "DF_MASTER_KEY": master,
            "DF_MASTER_KEY_PREVIOUS": None,
        },
    )

    async def body(db: Database) -> None:
        await initialize_source_epoch(db, master)
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        principal = await resolve_session(db, owner.token)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
            )
            await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        svc = service.SourceService(db, master, policy)
        source = await svc.create(
            principal, DatabaseSource("orders", "Orders", "postgresql", config), password
        )
        assert (await svc.test(principal, source.id)).ok
        await svc.enable(principal, source.id)
        registry = Registry()
        register_discovery(registry, settings)
        entry = registry.get("source_discovery")
        assert entry is not None
        job = await claim(db, ("source_discovery",), 2, "worker-synthetic")
        assert job is not None and job.target_id == source.id
        ctx = JobContext(db, job, SYSTEM_CLOCK)
        result = await entry.handler(ctx)
        assert result == {"object_count": 1, "column_count": 3, "truncated": False}
        async with db.in_tenant(tenant) as tx:
            batch = await tx.fetchrow(
                "SELECT id,status,object_count,column_count FROM df.source_discoveries "
                "WHERE source_id=$1",
                source.id,
            )
            assert (
                batch is not None and batch["status"] == "succeeded" and batch["column_count"] == 3
            )
            columns = await tx.fetch(
                """SELECT c.name,c.logical_type,c.comment FROM df.source_object_columns c
                JOIN df.source_objects o
                ON c.tenant_id=o.tenant_id AND c.object_id=o.id WHERE o.discovery_id=$1
                ORDER BY c.ordinal""",
                batch["id"],
            )
            assert [(c["name"], c["logical_type"]) for c in columns] == [
                ("id", "integer"),
                ("amount", "decimal(12,2)"),
                ("note", "string"),
            ]
            obj = await tx.fetchrow(
                "SELECT primary_key,comment,row_estimate,bytes_estimate FROM df.source_objects "
                "WHERE discovery_id=$1",
                batch["id"],
            )
            assert obj is not None
            assert obj["primary_key"] == ["id"] and obj["comment"] == "synthetic orders"
            assert obj["row_estimate"] == 2 and obj["bytes_estimate"] > 0
            assert columns[0]["comment"] == "primary identifier"
            await tx.execute(
                "UPDATE df.df_jobs SET status='done',finished_at=clock_timestamp(),locked_by='', "
                "locked_until=NULL WHERE id=$1",
                job.id,
            )
            discovery = uuid.uuid4()
            await tx.execute(
                """INSERT INTO df.source_discoveries(id,tenant_id,source_id,seq,config_version)
                VALUES($1,$2,$3,2,1)""",
                discovery,
                tenant,
                source.id,
            )
            next_job = await enqueue(
                tx,
                tenant_id=tenant,
                kind="source_discovery",
                target_id=source.id,
                idempotency_key=f"source-discovery:{discovery}",
                payload={"discovery_id": str(discovery), "config_version": 1},
            )
            assert next_job is not None
            await tx.execute(
                "UPDATE df.source_discoveries SET job_id=$2 WHERE id=$1", discovery, next_job
            )
            await tx.execute(
                "UPDATE df.sources SET discovery_status='running' WHERE id=$1", source.id
            )
        job2 = await claim(db, ("source_discovery",), 2, "worker-synthetic")
        assert job2 is not None

        async def denied(*args: Any, **kwargs: Any) -> Any:
            raise EgressDenied("egress_blocked", "synthetic failure")

        monkeypatch.setattr(postgres, "pin_target", denied)
        with pytest.raises(JobFailed, match="egress_blocked"):
            await entry.handler(JobContext(db, job2, SYSTEM_CLOCK))
        async with db.in_tenant(tenant) as tx:
            assert (
                await tx.fetchval("SELECT status FROM df.source_discoveries WHERE id=$1", discovery)
                == "failed"
            )
            assert (
                await tx.fetchval(
                    "SELECT count(*) FROM df.source_objects WHERE discovery_id=$1", batch["id"]
                )
                == 1
            )
            assert (
                await tx.fetchval("SELECT discovery_status FROM df.sources WHERE id=$1", source.id)
                == "failed"
            )
        stale = JobContext(db, job2, SYSTEM_CLOCK)
        stale.lease_lost.set()
        with pytest.raises(LeaseLost):
            await entry.handler(stale)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.df_jobs SET status='failed',finished_at=clock_timestamp(),"
                "locked_by='',locked_until=NULL WHERE id=$1",
                job2.id,
            )
            third = uuid.uuid4()
            await tx.execute(
                """INSERT INTO df.source_discoveries(id,tenant_id,source_id,seq,config_version)
                VALUES($1,$2,$3,3,1)""",
                third,
                tenant,
                source.id,
            )
            third_job = await enqueue(
                tx,
                tenant_id=tenant,
                kind="source_discovery",
                target_id=source.id,
                idempotency_key=f"source-discovery:{third}",
                payload={"discovery_id": str(third), "config_version": 1},
            )
            await tx.execute(
                "UPDATE df.source_discoveries SET job_id=$2 WHERE id=$1", third, third_job
            )
            await tx.execute(
                "UPDATE df.sources SET config_version=2,discovery_status='running' WHERE id=$1",
                source.id,
            )
        job3 = await claim(db, ("source_discovery",), 2, "worker-synthetic")
        assert job3 is not None
        with pytest.raises(JobNotNeeded, match="configuration_changed"):
            await entry.handler(JobContext(db, job3, SYSTEM_CLOCK))
        async with db.in_tenant(tenant) as tx:
            assert (
                await tx.fetchval("SELECT status FROM df.source_discoveries WHERE id=$1", third)
                == "failed"
            )
            assert (
                await tx.fetchval("SELECT discovery_status FROM df.sources WHERE id=$1", source.id)
                == "stale"
            )
            assert (
                await tx.fetchval(
                    "SELECT count(*) FROM df.source_objects WHERE discovery_id=$1", batch["id"]
                )
                == 1
            )

    run(with_db(migrated_db, body))
