"""迁移执行器与 05 §11 检查的集成用例(05 §1.7、§11、§17;14 §7.2;17 §2.3 必覆盖第 1 条)。"""

from __future__ import annotations

import asyncio
import dataclasses

import asyncpg
import pytest

from datafoundation.store import migrate
from datafoundation.store.migrate import MigrationError
from tests.support.doc_sql import FORWARD_MIGRATIONS
from tests.support.metadb import APP_ROLE, MetaCluster, MetaDb, run
from tests.support.metadb_fixtures import APP_VERSION

pytestmark = pytest.mark.live

BASELINES = [
    "0001_tenancy",
    "0002_connect",
    "0003_policy",
    "0004_actions_master",
    "0005_pipeline",
    "0006_semantic",
    "0007_ai",
    "0008_openapi",
    "0009_audit",
]
MIGRATIONS = [*BASELINES, *FORWARD_MIGRATIONS]


async def _df_tables(db: MetaDb) -> set[str]:
    rows = await db.super_execute(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE n.nspname = 'df' AND c.relkind IN ('r','p')"
    )
    return {r["relname"] for r in rows}


@pytest.mark.req("05:05-01")
@pytest.mark.req("15:S-08")
@pytest.mark.req("14:14-28")
def test_baselines_apply_on_empty_db_with_rls_everywhere(empty_db: MetaDb) -> None:
    """17 §2.3 必覆盖:空库迁移成功、全部租户表开 RLS、应用角色非超级用户无 BYPASSRLS。"""
    report = run(migrate.migrate(empty_db.owner_secret, APP_VERSION))
    assert list(report.applied) == MIGRATIONS
    rows = run(
        empty_db.super_execute(
            """SELECT c.relname, c.relrowsecurity
                 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'df' AND c.relkind IN ('r','p')
                  AND (EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = c.oid
                                 AND a.attname = 'tenant_id' AND NOT a.attisdropped)
                       OR c.relname = 'tenants')"""
        )
    )
    assert len(rows) > 60
    assert [r["relname"] for r in rows if not r["relrowsecurity"]] == []
    role = run(
        empty_db.super_execute(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = $1", APP_ROLE
        )
    )
    assert (role[0]["rolsuper"], role[0]["rolbypassrls"]) == (False, False)
    recorded = run(
        empty_db.super_execute("SELECT version, sha256, app_version FROM df.df_schema_migrations")
    )
    files = {m.version: m.sha256 for m in migrate.load_migrations()}
    assert {r["version"]: r["sha256"] for r in recorded} == files
    assert {r["app_version"] for r in recorded} == {APP_VERSION}
    # 第二次启动:什么都不执行
    again = run(migrate.migrate(empty_db.owner_secret, APP_VERSION))
    assert again.applied == ()


@pytest.mark.req("05:05-17")
def test_no_zens_signature_tables(migrated_db: MetaDb) -> None:
    names = ("schema_migrations", "records", "agent_turns", "ext_clients", "ext_installations")
    rows = run(
        migrated_db.super_execute(
            "SELECT relname FROM pg_class WHERE relname = ANY($1::text[])",
            [*names, "record_history"],
        )
    )
    assert rows == []


def _bad_role_cases() -> list[tuple[str, str]]:
    return [
        ("superuser", f"ALTER ROLE {APP_ROLE} SUPERUSER"),
        ("bypassrls", f"ALTER ROLE {APP_ROLE} BYPASSRLS"),
        ("createrole", f"ALTER ROLE {APP_ROLE} CREATEROLE"),
        ("createdb", f"ALTER ROLE {APP_ROLE} CREATEDB"),
        ("missing", f"ALTER ROLE {APP_ROLE} RENAME TO df_app_hidden"),
        ("zens_member", f"GRANT zens_app TO {APP_ROLE}"),
    ]


_RESTORE = {
    "superuser": f"ALTER ROLE {APP_ROLE} NOSUPERUSER",
    "bypassrls": f"ALTER ROLE {APP_ROLE} NOBYPASSRLS",
    "createrole": f"ALTER ROLE {APP_ROLE} NOCREATEROLE",
    "createdb": f"ALTER ROLE {APP_ROLE} NOCREATEDB",
    "missing": f"ALTER ROLE df_app_hidden RENAME TO {APP_ROLE}",
    "zens_member": f"REVOKE zens_app FROM {APP_ROLE}",
}


@pytest.mark.req("05:05-01")
@pytest.mark.req("16:SEP-2.4")
@pytest.mark.parametrize(("case", "break_sql"), _bad_role_cases(), ids=lambda v: str(v)[:12])
def test_bad_app_role_fails_first_step_without_tables(
    meta_cluster: MetaCluster, ns_empty_db: MetaDb, case: str, break_sql: str
) -> None:
    async def scenario() -> None:
        conn = await asyncpg.connect(meta_cluster.superuser_dsn)
        try:
            if case == "zens_member":
                await conn.execute(
                    "DO $$BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='zens_app')"
                    " THEN CREATE ROLE zens_app NOLOGIN; END IF; END$$"
                )
            await conn.execute(break_sql)
            try:
                with pytest.raises(MigrationError) as caught:
                    await migrate.migrate(ns_empty_db.owner_secret, APP_VERSION)
                assert caught.value.code == "failed"
                assert caught.value.version == "0001_tenancy"
            finally:
                await conn.execute(_RESTORE[case])
                if case == "zens_member":
                    await conn.execute("DROP ROLE zens_app")
        finally:
            await conn.close()
        assert await _df_tables(ns_empty_db) == set()

    run(scenario())


@pytest.mark.req("05:05-07")
@pytest.mark.req("14:14-28")
def test_digest_mismatch_refuses_and_applies_nothing(migrated_db: MetaDb) -> None:
    files = migrate.load_migrations()
    tampered = [
        dataclasses.replace(m, sha256="0" * 64) if m.version == "0003_policy" else m for m in files
    ]
    extra = migrate.Migration("0098_later", "a" * 64, "CREATE TABLE df.should_not_exist (x int);")
    with pytest.raises(MigrationError) as caught:
        run(migrate.migrate(migrated_db.owner_secret, APP_VERSION, [*tampered, extra]))
    assert caught.value.code == "digest_mismatch"
    assert str(caught.value) == (
        "数据库结构与程序版本不符:迁移 0003_policy 已被修改,请重建数据库或执行升级脚本"
    )
    assert "should_not_exist" not in run(_df_tables(migrated_db))
    with pytest.raises(MigrationError):
        run(migrate.verify(migrated_db.owner_secret, tampered))


@pytest.mark.req("05:05-07")
@pytest.mark.req("14:14-28")
def test_database_newer_than_program_is_refused(migrated_db: MetaDb) -> None:
    older_program = migrate.load_migrations()[:-1]
    with pytest.raises(MigrationError) as caught:
        run(migrate.migrate(migrated_db.owner_secret, APP_VERSION, older_program))
    assert caught.value.code == "downgrade"
    assert caught.value.version == MIGRATIONS[-1]


@pytest.mark.req("14:14-28")
def test_concurrent_start_runs_migrations_once(ns_empty_db: MetaDb) -> None:
    async def scenario() -> list[migrate.MigrationReport]:
        return list(
            await asyncio.gather(
                *(migrate.migrate(ns_empty_db.owner_secret, APP_VERSION) for _ in range(3))
            )
        )

    reports = run(scenario())
    applied = [r.applied for r in reports if r.applied]
    assert applied == [tuple(MIGRATIONS)]
    assert all(r.current == tuple(MIGRATIONS) for r in reports)


def test_verify_reports_pending_then_nothing(ns_empty_db: MetaDb) -> None:
    assert run(migrate.verify(ns_empty_db.owner_secret)) == MIGRATIONS
    run(migrate.migrate(ns_empty_db.owner_secret, APP_VERSION))
    assert run(migrate.verify(ns_empty_db.owner_secret)) == []
    run(migrate.wait_until_current(ns_empty_db.owner_secret, timeout=1))


def test_worker_wait_times_out_when_not_migrated(ns_empty_db: MetaDb) -> None:
    with pytest.raises(MigrationError) as caught:
        run(migrate.wait_until_current(ns_empty_db.owner_secret, timeout=0.2, interval=0.1))
    assert caught.value.code == "pending"


@pytest.mark.req("05:05-15")
def test_without_pgvector_skips_embeddings_only(meta_cluster: MetaCluster) -> None:
    from tests.support.metadb import NS_OWNER

    with meta_cluster.database(NS_OWNER, vector=False) as db:
        report = run(migrate.migrate(db.owner_secret, APP_VERSION))
        assert list(report.applied) == MIGRATIONS
        tables = run(_df_tables(db))
        assert "ai_embeddings" not in tables
        assert "ai_usage" in tables
    with meta_cluster.database(NS_OWNER, vector=True) as db:
        run(migrate.migrate(db.owner_secret, APP_VERSION))
        assert "ai_embeddings" in run(_df_tables(db))


_TAMPERS = [
    ("drop_policy", "DROP POLICY tenant_isolation ON df.datasets;", "检查 b"),
    ("grant_update", "GRANT UPDATE ON df.audit_log TO df_app;", "检查 c"),
    ("stray_table", "CREATE TABLE df.stray (x int);", "检查 a"),
    (
        "single_col_fk",
        "CREATE TABLE df.fk_probe (tenant_id uuid NOT NULL, ds uuid REFERENCES df.datasets(id));"
        " SELECT df.enable_tenant_rls('df.fk_probe', 'SELECT');",
        "检查 e",
    ),
]


@pytest.mark.req("05:05-02")
@pytest.mark.parametrize(("name", "tamper", "expect"), _TAMPERS, ids=[t[0] for t in _TAMPERS])
def test_selfcheck_catches_tampering_and_rolls_back(
    ns_empty_db: MetaDb, name: str, tamper: str, expect: str
) -> None:
    files = migrate.load_migrations()
    probe = migrate.Migration("0099_tamper_" + name, "b" * 64, tamper)
    with pytest.raises(MigrationError) as caught:
        run(migrate.migrate(ns_empty_db.owner_secret, APP_VERSION, [*files, probe]))
    assert expect in str(caught.value)
    assert run(_df_tables(ns_empty_db)) == set()


@pytest.mark.req("05:05-02")
def test_selfcheck_rerun_passes_on_clean_database(migrated_db: MetaDb) -> None:
    run(migrate.run_selfcheck(migrated_db.owner_secret))
