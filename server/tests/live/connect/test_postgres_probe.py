"""Actual isolated PG16 probe. The dedicated runner creates the synthetic DBs."""

from __future__ import annotations

import ipaddress
import secrets
import uuid
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import urlsplit

import asyncpg
import pytest

from datafoundation.config import Secret
from datafoundation.connect import postgres
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.postgres import discover_postgres, probe_postgres
from datafoundation.connect.source import PostgresConfig, parse_database_config
from tests.support.metadb import run

pytestmark = pytest.mark.live


@pytest.fixture
def target(
    monkeypatch: pytest.MonkeyPatch, live_dsn: Callable[[str], str]
) -> Iterator[tuple[PostgresConfig, Secret, EgressPolicy, str, str]]:
    raw = live_dsn("pg16")
    url = urlsplit(raw)
    assert url.hostname == "127.0.0.1" and url.port
    tag = uuid.uuid4().hex
    customer, zens, own, reader = (f"customer_{tag}", f"zens_{tag}", f"own_{tag}", f"reader_{tag}")
    password = secrets.token_hex(24)

    async def setup() -> None:
        admin = await asyncpg.connect(raw)
        try:
            await admin.execute(f"CREATE ROLE {reader} LOGIN PASSWORD '{password}'")  # noqa: S608
            for database in (customer, zens, own):
                await admin.execute(f"CREATE DATABASE {database}")  # noqa: S608
        finally:
            await admin.close()
        for database, ddl in (
            (
                customer,
                "CREATE TABLE public.orders(id integer PRIMARY KEY, "
                "amount numeric(12,2), note text)",
            ),
            (zens, "CREATE TABLE public.ext_installations(id integer)"),
            (own, "CREATE SCHEMA df; CREATE TABLE df.df_schema_migrations(id integer)"),
        ):
            conn = await asyncpg.connect(raw, database=database)
            try:
                await conn.execute(ddl)
                if database == customer:
                    await conn.execute("""
                        INSERT INTO public.orders VALUES (1, 12.99, 'one'),(2, 22.99, 'two');
                        COMMENT ON TABLE public.orders IS 'synthetic orders';
                        COMMENT ON COLUMN public.orders.id IS 'primary identifier';
                        ANALYZE public.orders
                    """)
                await conn.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {reader}")  # noqa: S608
            finally:
                await conn.close()

    async def cleanup() -> None:
        admin = await asyncpg.connect(raw)
        try:
            for database in (customer, zens, own):
                await admin.execute(f"DROP DATABASE IF EXISTS {database}")  # noqa: S608
            await admin.execute(f"DROP ROLE IF EXISTS {reader}")  # noqa: S608
        finally:
            await admin.close()

    try:
        run(setup())
        config = parse_database_config(
            "postgresql",
            "single",
            {
                "host": url.hostname,
                "port": url.port,
                "database": customer,
                "username": reader,
                "sslmode": "disable",
            },
        )
        assert isinstance(config, PostgresConfig)

        async def synthetic_pin(policy: EgressPolicy, host: str, port: int) -> PinnedTarget:
            # Test-only isolated loopback fixture. Production policy rejects it.
            assert host == url.hostname == "127.0.0.1" and port == url.port
            return PinnedTarget(host, ipaddress.ip_address(host), port)

        monkeypatch.setattr(postgres, "pin_target", synthetic_pin)
        yield config, Secret(password), EgressPolicy("single"), zens, own
    finally:
        run(cleanup())


@pytest.mark.asyncio
@pytest.mark.req("06:C-05")
async def test_real_readonly_metadata_probe(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],
) -> None:
    config, password, policy, zens, own = target
    probed = await probe_postgres(config, password, policy)
    assert probed.ok and probed.category == "ok" and not probed.warnings
    assert probed.server_version.startswith("16.")
    discovered = await discover_postgres(config, password, policy)
    table = next(table for table in discovered.tables if table.name == "orders")
    assert [(c.name, c.logical_type) for c in table.columns] == [
        ("id", "integer"),
        ("amount", "decimal(12,2)"),
        ("note", "string"),
    ]
    assert table.primary_key == ("id",)
    assert table.comment == "synthetic orders"
    assert table.columns[0].comment == "primary identifier"
    assert table.row_estimate == 2
    assert table.bytes_estimate is not None and table.bytes_estimate > 0
    wrong = await probe_postgres(config, Secret("wrong-synthetic"), policy)
    assert wrong.category == "auth_failed"
    assert not wrong.ok and "wrong-synthetic" not in repr(wrong)


@pytest.mark.asyncio
@pytest.mark.req("06:C-44")
async def test_real_main_program_signature_blocked(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],
) -> None:
    config, password, policy, zens, own = target
    main = config.model_copy(update={"database": zens})
    result = await probe_postgres(main, password, policy)
    assert not result.ok and result.category == "egress_blocked"
    own_config = config.model_copy(update={"database": own})
    assert (await probe_postgres(own_config, password, policy)).category == "egress_blocked"


@pytest.mark.asyncio
@pytest.mark.req("06:C-05")
async def test_real_source_permissions_and_filters(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],
) -> None:
    config, password, policy, _, _ = target
    missing_schema = config.model_copy(update={"schemas": ("missing_schema",)})
    result = await probe_postgres(missing_schema, password, policy)
    assert result.category == "permission_denied"
    missing_db = config.model_copy(update={"database": "does_not_exist"})
    assert (await probe_postgres(missing_db, password, policy)).category == "database_not_found"
    excluded = config.model_copy(update={"exclude_tables": ("public.orders",)})
    assert not (await discover_postgres(excluded, password, policy)).tables


@pytest.mark.security
@pytest.mark.req("06:C-05")
def test_service_crud_audit_real_source(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],
    migrated_db: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64

    from datafoundation.connect import service
    from datafoundation.connect.repository import SourceConflict
    from datafoundation.connect.service import SourceService, source_generation
    from datafoundation.connect.source import DatabaseSource
    from datafoundation.store import Database
    from datafoundation.tenancy.principal import resolve_session
    from tests.support.metadb_fixtures import with_db
    from tests.support.source_epoch import initialize_source_epoch
    from tests.support.tenants import new_member, new_tenant

    config, password, policy, _, _ = target
    monkeypatch.setattr(service, "pin_target", getattr(postgres, "pin_target"))  # noqa: B009

    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        other_tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        other = await new_member(db, other_tenant, identity="owner")
        member = await new_member(db, tenant)
        admin = await new_member(db, tenant, identity="admin")
        p_admin = await resolve_session(db, admin.token)
        p, p_other, p_member = (
            await resolve_session(db, owner.token),
            await resolve_session(db, other.token),
            await resolve_session(db, member.token),
        )

        for tenant_id in (tenant, other_tenant):
            async with db.in_tenant(tenant_id) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        master = Secret(base64.b64encode(bytes(range(32))).decode())
        await initialize_source_epoch(db, master)
        svc = SourceService(db, master, policy)
        spec = DatabaseSource("customer", "Customer", "postgresql", config)
        with pytest.raises(SourceConflict, match="permission_denied"):
            await svc.create(p_member, spec, password)
        created = await svc.create(p, spec, password)
        assert created.lifecycle == "draft" and created.credential_set
        assert created == await svc.get(p, created.id)
        with pytest.raises(SourceConflict, match="source_not_found"):
            await svc.get(p_admin, created.id)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                    resource_ref,actions)
                VALUES($1,'member',$2,'source',$3,ARRAY['discover'])""",
                tenant,
                str(admin.user_id),
                str(created.id),
            )
            await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
        assert (await svc.get(p_admin, created.id)).id == created.id
        with pytest.raises(SourceConflict, match="permission_denied"):
            await svc.test(p_admin, created.id)

        with pytest.raises(SourceConflict, match="source_not_found"):
            await svc.get(p_other, created.id)
        with pytest.raises(SourceConflict, match="source_not_verified"):
            await svc.enable(p, created.id)
        async with db.in_tenant(tenant) as tx:
            initial_generation = await source_generation(tx)
        assert (await svc.test(p, created.id)).ok
        assert (await svc.enable(p, created.id)).lifecycle == "enabled"
        async with db.in_tenant(tenant) as tx:
            assert initial_generation != await source_generation(tx)
            assert (
                await tx.fetchval(
                    "SELECT count(*) FROM df.df_jobs WHERE target_id=$1 "
                    "AND kind='source_discovery'",
                    created.id,
                )
                == 1
            )
            rows = await tx.fetch(
                "SELECT action,detail::text FROM df.audit_log WHERE target_id=$1 ORDER BY seq",
                str(created.id),
            )
            assert [row["action"] for row in rows] == [
                "source.create",
                "source.test",
                "source.enable",
            ]
            assert all(password.reveal() not in row["detail"] for row in rows)
        from dataclasses import replace

        bad_config = config.model_copy(update={"database": "does_not_exist"})
        with pytest.raises(SourceConflict, match="source_test_failed"):
            await svc.update(p, created.id, 1, replace(spec, config=bad_config))
        assert (await svc.get(p, created.id)).config_version == 1
        changed = await svc.update(
            p,
            created.id,
            1,
            replace(spec, config=config.model_copy(update={"include_tables": ("orders",)})),
        )
        assert changed.config_version == 2 and not changed.needs_retest
        with pytest.raises(SourceConflict, match="source_test_failed"):
            await svc.replace_credential(p, created.id, 2, Secret("wrong-synthetic"))
        assert (await svc.get(p, created.id)).config_version == 2
        assert (await svc.replace_credential(p, created.id, 2, password)).config_version == 3
        with pytest.raises(SourceConflict, match="source_in_use"):
            await svc.disable(p, created.id, (await svc.impact(p, created.id)).digest)
        # Complete the synthetic discovery job only; no product handler is claimed here.
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.df_jobs SET status='done',finished_at=clock_timestamp() "
                "WHERE target_id=$1",
                created.id,
            )
            await tx.execute(
                "UPDATE df.source_discoveries SET status='succeeded' WHERE source_id=$1", created.id
            )
        impact = await svc.impact(p, created.id)
        assert impact.count == 0
        with pytest.raises(SourceConflict, match="impact_changed"):
            await svc.disable(p, created.id, "wrong")
        assert (await svc.disable(p, created.id, impact.digest)).lifecycle == "disabled"
        await svc.delete(p, created.id, impact.digest)
        with pytest.raises(SourceConflict, match="source_not_found"):
            await svc.get(p, created.id)
        async with db.in_tenant(tenant) as tx:
            assert (
                await tx.fetchval(
                    "SELECT count(*) FROM df.sealed_secrets WHERE owner_id=$1", created.id
                )
                == 0
            )
            assert (
                await tx.fetchval("SELECT lifecycle FROM df.sources WHERE id=$1", created.id)
                == "deleted"
            )

    run(with_db(migrated_db, body))


@pytest.mark.asyncio
@pytest.mark.req("06:C-07")
async def test_real_compound_key_and_unknown_type(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],
    live_dsn: Callable[[str], str],
) -> None:
    config, password, policy, _, _ = target
    admin = await asyncpg.connect(live_dsn("pg16"), database=config.database)
    try:
        await admin.execute("""
            ALTER TABLE public.orders DROP CONSTRAINT orders_pkey;
            ALTER TABLE public.orders ADD PRIMARY KEY(note,id);
            ALTER TABLE public.orders ADD COLUMN opaque point;
            COMMENT ON COLUMN public.orders.opaque IS 'opaque';
            ANALYZE public.orders
        """)
    finally:
        await admin.close()
    result = await discover_postgres(config, password, policy)
    table = next(t for t in result.tables if t.name == "orders")
    assert table.primary_key == ("note", "id")
    assert table.columns[-1].name == "opaque"
    assert table.columns[-1].logical_type == "unknown"
    assert table.columns[-1].comment == "opaque"
    assert table.row_estimate == 2 and not result.truncated


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-44")
async def test_real_pg_relation_kind_and_internal_signature(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],
    live_dsn: Callable[[str], str],
) -> None:
    config, password, policy, _, _ = target
    admin = await asyncpg.connect(live_dsn("pg16"), database=config.database)
    try:
        await admin.execute("""
            CREATE VIEW public.orders_view AS SELECT id FROM public.orders;
            CREATE MATERIALIZED VIEW public.orders_materialized AS SELECT id FROM public.orders;
            CREATE TABLE public.partition_parent(id integer) PARTITION BY RANGE(id);
            CREATE TABLE public.partition_child PARTITION OF public.partition_parent
              FOR VALUES FROM (0) TO (100);
            CREATE TABLE public.schema_migrations(version text);
            INSERT INTO public.schema_migrations VALUES ('customer-migration')
        """)
        assert config.username.startswith("reader_") and config.username[7:].isalnum()
        await admin.execute(  # noqa: S608
            f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {config.username}"
        )
        assert (await probe_postgres(config, password, policy)).ok
        discovered = await discover_postgres(config, password, policy)
        kinds = {table.name: table.kind for table in discovered.tables}
        assert kinds["orders"] == "r" and kinds["orders_view"] == "v"
        assert kinds["orders_materialized"] == "m" and kinds["partition_parent"] == "p"
        assert kinds["partition_child"] == "r"
        await admin.execute("INSERT INTO public.schema_migrations VALUES ('0001_tenancy')")
        blocked = await probe_postgres(config, password, policy)
        assert not blocked.ok and blocked.category == "egress_blocked"
    finally:
        await admin.close()
