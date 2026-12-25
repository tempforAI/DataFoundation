"""Real current PostgreSQL discovery → registered dataset through page API."""

from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

import asyncpg
import httpx
import pytest

from datafoundation.ai.catalog_service import register_catalog
from datafoundation.ai.runtime import catalog_available, mark_catalog
from datafoundation.api.app import create_app
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import postgres, service
from datafoundation.connect.catalog_routes import router as catalog
from datafoundation.connect.discovery import register_discovery
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.http.dataset_routes import router as details
from datafoundation.connect.source import PostgresConfig
from datafoundation.connect.source_routes import router as sources
from datafoundation.jobs.queue import claim, finish
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant

pytest_plugins = ["tests.live.connect.test_postgres_probe"]


@pytest.mark.live
@pytest.mark.security
@pytest.mark.req("12:12-04")
def test_current_real_discovery_registered_pg_table(
    migrated_db: MetaDb,
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],
    live_dsn: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, password, policy, _, _ = target
    monkeypatch.setattr(service, "pin_target", getattr(postgres, "pin_target"))  # noqa: B009
    settings = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.SERVER
    )

    async def body(db: Database) -> None:
        await initialize_source_epoch(db, settings.master_key)
        # DDL only in the dedicated fixture database created by target.
        native = await asyncpg.connect(live_dsn("pg16"), database=config.database)
        try:
            await native.execute("""ALTER TABLE public.orders ADD COLUMN api_key text,
                ADD COLUMN _df_system text, ADD COLUMN ip_address inet;
                CREATE TABLE public.customers(id integer PRIMARY KEY,password text,full_name text);
                CREATE TABLE public.devices(id integer PRIMARY KEY,device_name text);
                """)
            # Fixture role is generated lowercase alphanumerics/underscores.
            assert (
                config.username.startswith("reader_") and config.username.replace("_", "").isalnum()
            )
            await native.execute(
                f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {config.username}"
            )  # noqa: S608
        finally:
            await native.close()
        tenant, foreign = await new_tenant(db), await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        manager = await new_member(db, tenant)
        member = await new_member(db, tenant)
        outsider = await new_member(db, foreign, identity="owner")
        for tid in (tenant, foreign):
            async with db.in_tenant(tid) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        app = create_app(settings, db, StaticReadiness(), routers=[sources, catalog, details])

        def auth(token: str, csrf: bool = True) -> dict[str, str]:
            result = {"cookie": f"__Host-df_session={token}; __Host-df_csrf=x"}
            if csrf:
                result["x-csrf-token"] = "x"
            return result

        own, mgr, limited, other = (
            auth(owner.token),
            auth(manager.token),
            auth(member.token),
            auth(outsider.token),
        )
        registry = Registry()
        register_discovery(registry, settings)
        register_catalog(registry, None)
        worker = mark_catalog("fixture:1:deadbeef", registry)

        async def ready() -> bool:
            return await catalog_available(db, settings)

        app.state.ai_catalog_available = ready
        entry = registry.get("source_discovery")
        assert entry is not None

        async def discovery(source_id: UUID) -> dict[str, UUID]:
            job = await claim(db, ("source_discovery",), 2, "catalog-registration-worker")
            assert job is not None and job.target_id == source_id
            result = await entry.handler(JobContext(db, job, SYSTEM_CLOCK))
            assert result is not None and result["object_count"] == 3 and not result["truncated"]
            async with db.in_tenant(tenant) as tx:
                assert await finish(tx, job, "done", result=result)
                rows = await tx.fetch(
                    """SELECT o.id,o.object_name FROM df.source_objects o
                    JOIN df.source_discoveries d
                    ON o.discovery_id=d.id WHERE d.source_id=$1 ORDER BY d.seq DESC LIMIT 3""",
                    source_id,
                )
                return {r["object_name"]: r["id"] for r in rows}

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as api:
            pg = await api.post(
                "/api/v1/sources",
                headers=own,
                json={
                    "key": "customer_data",
                    "name": "Customer data",
                    "type": "postgresql",
                    "config": config.model_dump(mode="json"),
                    "credentials": {"password": password.reveal()},
                },
            )
            assert pg.status_code == 201, pg.text
            source_id = UUID(pg.json()["id"])
            purl = f"/api/v1/sources/{source_id}"
            assert (await api.post(purl + "/test", headers=own)).json()["ok"]
            assert (await api.post(purl + "/enable", headers=own)).status_code == 200
            old = await discovery(source_id)
            principal = await resolve_session(db, owner.token)
            assert principal is not None
            await service.SourceService(db, settings.master_key, policy).discover(
                principal, source_id
            )
            objects = await discovery(source_id)
            assert old["orders"] != objects["orders"]
            path = "/api/v1/datasets"
            request = {
                "source_id": str(source_id),
                "source_config_version": 1,
                "method": "table",
                "object_id": str(objects["orders"]),
            }
            # Same source version but old discovery object is no longer trusted.
            assert (
                await api.post(path, headers=own, json=request | {"object_id": str(old["orders"])})
            ).status_code == 404
            assert (
                await api.post(path, headers=own, json=request | {"source_config_version": 2})
            ).status_code == 409
            assert (await api.post(path, headers=other, json=request)).status_code == 404
            assert (
                await api.post(path, headers=auth(owner.token, False), json=request)
            ).status_code == 403
            assert (
                await api.post(
                    path, headers=own, json=request | {"method": "view_sql", "view_sql": "SELECT 1"}
                )
            ).status_code == 422
            assert (
                await api.post(path, headers=own, json=request | {"primary_key": ["amount"]})
            ).status_code == 422
            assert (
                await api.post(path, headers=own, json=request | {"name": "_df_x"})
            ).status_code == 422
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.feature_grants SET "
                    "features=ARRAY['df.catalog.view','df.dataset.manage'] "
                    "WHERE role_key='member'"
                )
                for who, actions in ((manager, ["discover", "manage"]), (member, ["discover"])):
                    await tx.execute(
                        """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                    resource_ref,actions)
                        VALUES($1,'member',$2,'source',$3,$4)""",
                        tenant,
                        str(who.user_id),
                        str(source_id),
                        actions,
                    )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            assert (await api.post(path, headers=limited, json=request)).status_code == 403
            assert (await api.post(path, headers=mgr, json=request)).status_code == 403
            async with db.in_tenant(tenant) as tx:
                assert await tx.fetchval("SELECT count(*) FROM df.datasets") == 0
                before = await tx.fetchval("SELECT policy_version FROM df.tenants")
            success = await api.post(
                path,
                headers=own,
                json=request | {"hidden_columns": ["note"], "required_filters": ["id"]},
            )
            assert success.status_code == 201, success.text
            data = success.json()
            assert data["catalog_job_id"] is None
            assert data["full_name"] == "customer_data.orders" and data["primary_key"] == ["id"]
            assert data["required_filters"] == ["id"] and data["policy_version"] == before + 1
            columns = {c["name"]: c for c in data["columns"]}
            assert set(columns) == {"id", "amount", "api_key"}
            assert (
                columns["api_key"]["sensitivity"] == "secret"
                and columns["api_key"]["suspected_credential"]
            )
            assert all(c["sensitivity_pending"] for c in columns.values())
            assert (
                await api.post(path, headers=own, json=request | {"name": "orders_alias"})
            ).status_code == 409
            tree = await api.get("/api/v1/catalog/tree", headers=own)
            assert (
                tree.status_code == 200
                and tree.json()["spaces"][0]["datasets"][0]["queryable"] is False
            )
            # The actual worker's heartbeat marks its mounted catalog
            # handler. A ready worker plus owner management allows enqueue.
            async with db.platform() as tx:
                await tx.execute(
                    """INSERT INTO df.df_worker_heartbeats
                    (worker_id,host,role,version,started_at,beat_at)
                    VALUES($1,'fixture','worker','test',clock_timestamp(),clock_timestamp())""",
                    worker,
                )
            assert await ready()
            device = await api.post(
                path, headers=own, json=request | {"object_id": str(objects["devices"])}
            )
            assert device.status_code == 201, device.text
            job_id = device.json()["catalog_job_id"]
            assert job_id is not None
            job = await claim(db, ("ai_catalog",), 2, worker)
            assert job is not None and str(job.id) == job_id
            catalog_entry = registry.get("ai_catalog")
            assert catalog_entry is not None
            result = await catalog_entry.handler(JobContext(db, job, SYSTEM_CLOCK))
            assert result is not None and result["catalogued"] >= 0
            async with db.in_tenant(tenant) as tx:
                assert await finish(tx, job, "done", result=result)
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.audit_log WHERE action='ai.catalog.complete' "
                        "AND detail->>'job_id'=$1",
                        job_id,
                    )
                    == 1
                )
            # Allow a real source manager to register a different table only
            # after a preexisting space grant permits dataset discovery.
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                    resource_ref,actions)
                    VALUES($1,'member',$2,'space','customer_data',ARRAY['discover'])""",
                    tenant,
                    str(manager.user_id),
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
                grants_before = await tx.fetchval("SELECT count(*) FROM df.grants")
            customer = await api.post(
                path, headers=mgr, json=request | {"object_id": str(objects["customers"])}
            )
            assert customer.status_code == 201, customer.text
            assert "password" not in customer.text and customer.json()["my_actions"] == ["discover"]
            assert customer.json()["catalog_job_id"] is None
            async with db.in_tenant(tenant) as tx:
                assert await tx.fetchval("SELECT count(*) FROM df.datasets") == 3
                assert await tx.fetchval("SELECT count(*) FROM df.grants") == grants_before
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.lineage_edges WHERE via_type='registration'"
                    )
                    == 3
                )
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.audit_log WHERE action='dataset.create'"
                    )
                    == 3
                )
                await tx.execute(
                    "UPDATE df.sources SET discovery_status='stale' WHERE id=$1", source_id
                )
            assert (
                await api.post(path, headers=own, json=request | {"name": "stale"})
            ).status_code == 409

    run(with_db(migrated_db, body))
