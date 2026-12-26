"""Forward-only native identity migration and real PG discovery replacement guard."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from uuid import UUID, uuid4

import asyncpg
import pytest

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import postgres, service
from datafoundation.connect.discovery import register_discovery
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.native_identity import DB_IDENTITY_SQL, parse_bound
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.jobs.queue import claim
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.store import Database, migrate
from datafoundation.store.errors import CheckViolation
from datafoundation.tenancy.principal import resolve_session
from tests.live.connect.test_postgres_probe import target  # noqa: F401
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import APP_VERSION, with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant

pytestmark = pytest.mark.live


@pytest.mark.security
@pytest.mark.req("05:05-07")
def test_0015_forward_upgrade_preserves_legacy_null_and_shape(ns_empty_db: MetaDb) -> None:
    files = [f for f in migrate.load_migrations() if f.version <= "0015_source_object_identity"]
    assert files[-2].version == "0014_audit_export_kind"
    assert files[-1].version == "0015_source_object_identity"
    run(migrate.migrate(ns_empty_db.owner_secret, APP_VERSION, files[:-1]))

    async def create(db: Database) -> tuple[UUID, UUID, UUID]:
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        source, discovery, obj = uuid4(), uuid4(), uuid4()
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.sources(id,tenant_id,key,name,type,config,owner_id,
                max_concurrency)
                VALUES($1,$2,'sales','Sales','postgresql','{}'::jsonb,$3,4)""",
                source,
                tenant,
                owner.user_id,
            )
            await tx.execute(
                """INSERT INTO df.source_discoveries(id,tenant_id,source_id,seq,
                status,config_version,finished_at)
                VALUES($1,$2,$3,1,'succeeded',1,clock_timestamp())""",
                discovery,
                tenant,
                source,
            )
            await tx.execute(
                """INSERT INTO df.source_objects(id,tenant_id,discovery_id,schema_name,
                object_name,object_kind) VALUES($1,$2,$3,'public','legacy','table')""",
                obj,
                tenant,
                discovery,
            )
        return tenant, discovery, obj

    tenant, discovery, obj = run(with_db(ns_empty_db, create))
    result = run(migrate.migrate(ns_empty_db.owner_secret, APP_VERSION, files))
    assert result.applied == ("0015_source_object_identity",)

    async def verify(db: Database) -> None:
        async with db.in_tenant(tenant) as tx:
            assert await tx.fetchval(
                "SELECT native_identity IS NULL FROM df.source_objects WHERE id=$1", obj
            )
            value = {
                "driver": "postgresql",
                "system_identifier": "18446744073709551615",
                "database_oid": 4294967295,
                "relation_oid": 1,
                "config_version": 1,
            }
            await tx.execute(
                """INSERT INTO df.source_objects(tenant_id,discovery_id,schema_name,object_name,
                object_kind,native_identity) VALUES($1,$2,'public','verified','table',$3::jsonb)""",
                tenant,
                discovery,
                json.dumps(value),
            )
            parsed = parse_bound(
                await tx.fetchval(
                    "SELECT native_identity::text FROM df.source_objects "
                    "WHERE object_name='verified'"
                ),
                1,
            )
            assert parsed is not None and parsed.json() == value
        for invalid in (
            {},
            dict(value, driver="mysql"),
            dict(value, system_identifier="18446744073709551616"),
            dict(value, relation_oid=-1),
            dict(value, database_oid="3"),
            dict(value, config_version=1.5),
            dict(value, extra="untrusted"),
        ):
            with pytest.raises(CheckViolation):
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.source_objects SET native_identity=$2::jsonb WHERE id=$1",
                        obj,
                        json.dumps(invalid),
                    )
        other = await new_tenant(db)
        async with db.in_tenant(other) as tx:
            assert await tx.fetchval("SELECT count(*) FROM df.source_objects") == 0

    run(with_db(ns_empty_db, verify))


@pytest.mark.security
@pytest.mark.req("06:C-07")
@pytest.mark.req("06:C-08")
def test_actual_identity_unknown_and_same_shape_replacement_across_discoveries(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],  # noqa: F811
    live_dsn: Callable[[str], str],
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
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
            )
            await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        p = await resolve_session(db, owner.token)
        svc = service.SourceService(db, settings.master_key, policy)
        source = await svc.create(
            p, DatabaseSource("orders", "Orders", "postgresql", config), password
        )
        assert (await svc.test(p, source.id)).ok
        await svc.enable(p, source.id)
        jobs = Registry()
        register_discovery(jobs, settings)
        entry = jobs.get("source_discovery")
        assert entry is not None

        async def complete() -> UUID:
            job = await claim(db, ("source_discovery",), 2, "synthetic-identity")
            assert job is not None
            result = await entry.handler(JobContext(db, job, SYSTEM_CLOCK))
            assert result is not None and result["truncated"] is False
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """UPDATE df.df_jobs SET status='done',finished_at=clock_timestamp(),
                    locked_by='',locked_until=NULL WHERE id=$1""",
                    job.id,
                )
            return UUID(job.payload["discovery_id"])

        admin = await asyncpg.connect(live_dsn("pg16"), database=config.database)
        try:
            first = await complete()
            actual = await admin.fetchrow(DB_IDENTITY_SQL)
            oid = await admin.fetchval("SELECT 'public.orders'::regclass::oid::bigint")
            async with db.in_tenant(tenant) as tx:
                stored = parse_bound(
                    await tx.fetchval(
                        """SELECT native_identity::text FROM df.source_objects
                    WHERE discovery_id=$1 AND object_name='orders'""",
                        first,
                    ),
                    1,
                )
                assert stored is not None
                assert stored.relation.database.system_identifier == actual["system_identifier"]
                assert stored.relation.database.database_oid == actual["database_oid"]
                assert stored.relation.relation_oid == oid
                dataset = uuid4()
                col = uuid4()
                await tx.execute(
                    """INSERT INTO df.datasets(id,tenant_id,space,name,kind,origin,
                    source_id,physical,owner_id)
                    VALUES($1,$2,'orders','orders','federated','table',$3,$4::jsonb,$5)""",
                    dataset,
                    tenant,
                    source.id,
                    json.dumps(
                        {
                            "schema": "public",
                            "table": "orders",
                            "config_version": 1,
                            "discovery_id": str(first),
                            "native_identity": stored.json(),
                        }
                    ),
                    owner.user_id,
                )
                await tx.execute(
                    """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                    logical_type,engine_type) VALUES($1,$2,$3,1,'id','integer','INTEGER')""",
                    col,
                    tenant,
                    dataset,
                )
                version = await tx.fetchval("SELECT policy_version FROM df.tenants")
            # Explicitly revoked on this disposable source only. Metadata can
            # still be read, but identity is genuinely unknown, not synthesized.
            await admin.execute(
                "REVOKE EXECUTE ON FUNCTION pg_catalog.pg_control_system() FROM PUBLIC"
            )
            await svc.discover(p, source.id)
            unknown = await complete()
            async with db.in_tenant(tenant) as tx:
                assert await tx.fetchval(
                    """SELECT native_identity IS NULL FROM df.source_objects
                    WHERE discovery_id=$1 AND object_name='orders'""",
                    unknown,
                )
                assert await tx.fetchval(
                    "SELECT schema_drift IS NULL FROM df.datasets WHERE id=$1", dataset
                )
                assert await tx.fetchval(
                    "SELECT removed_at IS NULL FROM df.dataset_columns WHERE id=$1", col
                )
                assert await tx.fetchval("SELECT policy_version FROM df.tenants") == version
            await admin.execute(
                "GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_system() TO PUBLIC"
            )
            await admin.execute("""
                ALTER TABLE public.orders RENAME TO old_orders;
                CREATE TABLE public.orders (LIKE public.old_orders INCLUDING ALL);
                INSERT INTO public.orders SELECT * FROM public.old_orders;
                DROP TABLE public.old_orders
            """)
            assert config.username.startswith("reader_") and config.username[7:].isalnum()
            await admin.execute(f"GRANT SELECT ON public.orders TO {config.username}")  # noqa: S608
            new_oid = await admin.fetchval("SELECT 'public.orders'::regclass::oid::bigint")
            assert new_oid != oid
            await svc.discover(p, source.id)
            replaced = await complete()
            async with db.in_tenant(tenant) as tx:
                observed = parse_bound(
                    await tx.fetchval(
                        """SELECT native_identity::text FROM df.source_objects
                    WHERE discovery_id=$1 AND object_name='orders'""",
                        replaced,
                    ),
                    1,
                )
                assert observed is not None and observed.relation.relation_oid == new_oid
                drift = json.loads(
                    await tx.fetchval(
                        "SELECT schema_drift::text FROM df.datasets WHERE id=$1", dataset
                    )
                )
                assert drift["native_identity_changed"] and drift["removed_column_ids"] == [
                    str(col)
                ]
                assert "system_identifier" not in drift and "relation_oid" not in drift
                assert await tx.fetchval(
                    "SELECT removed_at IS NOT NULL FROM df.dataset_columns WHERE id=$1", col
                )
                assert await tx.fetchval("SELECT policy_version FROM df.tenants") == version + 1
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.notifications WHERE kind='schema_drift'"
                    )
                    == 1
                )
        finally:
            await admin.close()

    run(with_db(migrated_db, body))
