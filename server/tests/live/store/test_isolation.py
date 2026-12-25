"""行级安全、只增表、特权函数、jti、访问审计分区(05-03/04/05/06/10/14;15 V-04、V-21、D-13)。"""

from __future__ import annotations

import uuid
from typing import Any

import asyncpg
import pytest

from datafoundation.store import (
    Database,
    ForeignKeyViolation,
    InsufficientPrivilege,
    StoreError,
    TenantContextMissing,
)
from datafoundation.store.db import _SET_TENANT
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_tenant

pytestmark = pytest.mark.live
APPEND_ONLY = (
    "access_log",
    "audit_log",
    "audit_anchors",
    "audit_integrity_checks",
    "ai_usage",
    "semantic_releases",
)


async def insert_source(db: Database, tenant_id: uuid.UUID, key: str = "erp") -> uuid.UUID:
    async with db.in_tenant(tenant_id) as tx:
        value = await tx.fetchval(
            """INSERT INTO df.sources (tenant_id, key, name, type, max_concurrency, owner_id)
               VALUES ($1, $2, $2, 'postgresql', 4, $3) RETURNING id""",
            tenant_id,
            key,
            uuid.uuid4(),
        )
    return uuid.UUID(str(value))


async def insert_access(db: Database, tenant_id: uuid.UUID) -> None:
    async with db.in_tenant(tenant_id) as tx:
        await tx.execute(
            """INSERT INTO df.access_log (tenant_id, request_id, channel, origin, principal_kind,
                                          principal_id, status)
               VALUES ($1, $2, 'web', 'console', 'member', 'u', 'ok')""",
            tenant_id,
            uuid.uuid4(),
        )


@pytest.mark.req("05:05-03")
def test_tenant_table_without_context_fails_even_after_a_tenant_transaction(
    migrated_db: MetaDb,
) -> None:
    async def body() -> None:
        conn = await asyncpg.connect(migrated_db.app_dsn)
        try:
            with pytest.raises(asyncpg.PostgresError):
                await conn.fetchval("SELECT count(*) FROM df.sources")
            async with conn.transaction():
                await conn.execute(_SET_TENANT, str(uuid.uuid4()))
                await conn.fetchval("SELECT count(*) FROM df.sources")
            with pytest.raises(asyncpg.PostgresError, match="uuid"):
                await conn.fetchval("SELECT count(*) FROM df.sources")
        finally:
            await conn.close()

    run(body())


@pytest.mark.req("05:05-03")
def test_store_reports_missing_tenant_context_as_its_own_error(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        with pytest.raises(TenantContextMissing):
            async with db.platform() as tx:
                await tx.fetchval("SELECT count(*) FROM df.datasets")

    run(with_db(migrated_db, body))


@pytest.mark.req("05:05-04")
@pytest.mark.req("15:V-04")
def test_two_tenants_cannot_see_or_write_each_others_rows(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        a, b = await new_tenant(db, "甲"), await new_tenant(db, "乙")
        source_a = await insert_source(db, a)
        await insert_access(db, a)
        async with db.in_tenant(b) as tx:
            for table in ("sources", "access_log", "audit_log", "tenants", "feature_grants"):
                assert await tx.fetchval(f"SELECT count(*) FROM df.{table}") == (  # noqa: S608
                    1
                    if table in ("tenants", "audit_log")
                    else (2 if table == "feature_grants" else 0)
                )
            assert await tx.fetchval("SELECT count(*) FROM df.tenants WHERE id = $1", a) == 0
        with pytest.raises(InsufficientPrivilege):  # WITH CHECK
            async with db.in_tenant(b) as tx:
                await tx.execute(
                    """INSERT INTO df.sources
                         (tenant_id, key, name, type, max_concurrency, owner_id)
                       VALUES ($1, 'crm', 'crm', 'mysql', 4, $2)""",
                    a,
                    uuid.uuid4(),
                )
        with pytest.raises(ForeignKeyViolation):  # 复合外键:B 的数据集引用 A 的数据源
            async with db.in_tenant(b) as tx:
                await tx.execute(
                    """INSERT INTO df.datasets (tenant_id, space, name, kind, origin, source_id,
                                                physical, owner_id)
                       VALUES ($1, 'erp', 'orders', 'federated', 'table', $2, '{}', $3)""",
                    b,
                    source_a,
                    uuid.uuid4(),
                )
        async with db.in_tenant(a) as tx:
            assert await tx.fetchval("SELECT count(*) FROM df.sources") == 1
            assert await tx.fetchval("SELECT count(*) FROM df.access_log") == 1

    run(with_db(migrated_db, body))


@pytest.mark.req("05:05-05")
@pytest.mark.req("15:V-21")
@pytest.mark.req("15:D-13")
@pytest.mark.parametrize("table", APPEND_ONLY)
def test_app_role_cannot_update_or_delete_append_only_tables(
    migrated_db: MetaDb, table: str
) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        await insert_access(db, tenant)
        for statement in (
            f"UPDATE df.{table} SET tenant_id = tenant_id",  # noqa: S608
            f"DELETE FROM df.{table}",  # noqa: S608
        ):
            with pytest.raises(InsufficientPrivilege):
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(statement)

    run(with_db(migrated_db, body))


@pytest.mark.req("05:05-05")
def test_owner_retention_cleanup_can_delete_audit_rows(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        await insert_access(db, tenant)
        deleted = await migrated_db.owner_fetch(
            "WITH d AS (DELETE FROM df.access_log WHERE tenant_id = $1 RETURNING 1)"
            " SELECT count(*) AS n FROM d",
            tenant,
        )
        assert deleted[0]["n"] == 1

    run(with_db(migrated_db, body))


@pytest.mark.req("05:05-06")
def test_only_declared_security_definer_functions_all_locked_down(migrated_db: MetaDb) -> None:
    rows = run(
        migrated_db.owner_fetch(
            """SELECT p.proname, p.proconfig, pg_get_userbyid(p.proowner) AS owner_role,
                       p.prorettype='pg_catalog.trigger'::regtype AS returns_trigger,
                       ARRAY(SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
                             WHERE t.tgfoid=p.oid AND NOT t.tgisinternal
                             ORDER BY c.relname) AS trigger_tables,
                       has_function_privilege('df_app', p.oid, 'EXECUTE') AS app_exec,
                       EXISTS (SELECT 1
                                 FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
                                WHERE a.grantee = 0 AND a.privilege_type = 'EXECUTE') AS public_exec
                  FROM pg_proc AS p JOIN pg_namespace AS n ON n.oid = p.pronamespace
                 WHERE n.nspname = 'df' AND p.prosecdef ORDER BY p.proname"""
        )
    )
    # The five original cross-tenant functions retain their exact application
    # callable boundary. New forward fences are trigger-only, not an expansion
    # of cross-tenant application calls. Their precise attached table is proven.
    callable_names = {
        "claim_job",
        "list_tenants",
        "release_host_jobs",
        "resolve_app_key",
        "resolve_session",
    }
    trigger_only = {
        "identity_envelope_epoch_fence": "master_sync_state",
        "lake_provision_status_fence": "tenant_lake_catalogs",
        "platform_envelope_epoch_fence": "platform_secrets",
        "tenant_envelope_epoch_fence": "sealed_secrets",
    }
    assert [r["proname"] for r in rows] == sorted(callable_names | set(trigger_only))
    for row in rows:
        name = row["proname"]
        assert [str(x).replace(" ", "") for x in row["proconfig"]] == ["search_path=pg_catalog,df"]
        assert row["owner_role"] == migrated_db.owner and not row["public_exec"]
        if name in callable_names:
            assert row["app_exec"] and not row["returns_trigger"] and row["trigger_tables"] == []
        else:
            assert not row["app_exec"] and row["returns_trigger"]
            assert row["trigger_tables"] == [trigger_only[name]]


@pytest.mark.req("05:05-06")
def test_resolve_session_ignores_ended_and_expired_sessions(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> list[Any]:
        tenant = await new_tenant(db)
        live, ended, expired = (bytes([i]) * 32 for i in (1, 2, 3))
        async with db.in_tenant(tenant) as tx:
            for digest, extra in ((live, ""), (ended, "ended"), (expired, "expired")):
                await tx.execute(
                    """INSERT INTO df.web_sessions (tenant_id, user_id, token_hash, idle_expires_at,
                         absolute_expires_at, ended_at, end_reason)
                       VALUES ($1, $2, $3,
                               clock_timestamp()
                                 + CASE WHEN $4 = 'expired' THEN interval '-1 minute'
                                        ELSE interval '30 minutes' END,
                               clock_timestamp() + interval '1 hour',
                               CASE WHEN $4 = 'ended' THEN clock_timestamp() END,
                               CASE WHEN $4 = 'ended' THEN 'logout' END)""",
                    tenant,
                    uuid.uuid4(),
                    digest,
                    extra,
                )
        found = []
        async with db.platform() as tx:
            for digest in (live, ended, expired):
                found.append(
                    await tx.fetchval("SELECT tenant_id FROM df.resolve_session($1)", digest)
                )
        return found

    assert [x is not None for x in run(with_db(migrated_db, body))] == [True, False, False]


@pytest.mark.req("05:05-10")
def test_jti_second_insert_is_zero_rows(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> list[str]:
        tenant = await new_tenant(db)
        jti = uuid.uuid4()
        results = []
        for _ in range(2):
            async with db.in_tenant(tenant) as tx:
                results.append(
                    await tx.execute(
                        """INSERT INTO df.zens_used_jti (tenant_id, jti, purpose, exp)
                           VALUES ($1, $2, 'action', clock_timestamp() + interval '1 minute')
                           ON CONFLICT DO NOTHING""",
                        tenant,
                        jti,
                    )
                )
        return results

    assert run(with_db(migrated_db, body)) == ["INSERT 0 1", "INSERT 0 0"]


@pytest.mark.req("05:05-14")
def test_access_log_partitions_are_idempotent_protected_and_routed(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        await insert_access(db, tenant)

    run(with_db(migrated_db, body))
    again = run(migrated_db.owner_fetch("SELECT df.ensure_access_log_partitions(3) AS n"))
    assert again[0]["n"] == 0
    parts = run(
        migrated_db.owner_fetch(
            """SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity,
                      (SELECT count(*) FROM pg_policies p
                        WHERE p.schemaname = 'df' AND p.tablename = c.relname) AS policies
                 FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid
                WHERE i.inhparent = 'df.access_log'::regclass"""
        )
    )
    assert len(parts) >= 4  # 当月 + 往后 3 个月 + default
    assert all(p["relrowsecurity"] and p["policies"] >= 1 for p in parts)
    default_rows = run(migrated_db.owner_fetch("SELECT count(*) AS n FROM df.access_log_default"))
    assert default_rows[0]["n"] == 0
    dropped = run(
        migrated_db.owner_fetch(
            "SELECT df.drop_access_log_partitions_before(date_trunc('month', now())) AS n"
        )
    )
    assert dropped[0]["n"] == 0  # 当月分区的上界晚于截止时刻,不删
    assert run(migrated_db.owner_fetch("SELECT count(*) AS n FROM df.access_log"))[0]["n"] == 1


def test_store_error_types_are_driver_free() -> None:
    assert issubclass(TenantContextMissing, StoreError)
