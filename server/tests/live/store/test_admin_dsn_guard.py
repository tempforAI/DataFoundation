"""实际元数据库 admin DSN 防误配: 迁移前验证两个角色的连接指向同一真实库。"""

from __future__ import annotations

import pytest

from datafoundation.store import migrate
from datafoundation.store.selfcheck import SelfCheckFailed
from tests.support.bootproc import run_boot
from tests.support.env import base_env
from tests.support.metadb import NS_OWNER, MetaCluster, MetaDb, run

pytestmark = pytest.mark.live


def no_df_schema(meta: MetaDb) -> bool:
    rows = run(meta.owner_fetch("SELECT to_regnamespace('df') IS NULL AS clean"))
    return bool(rows[0]["clean"])


def mark_foreign_database(meta: MetaDb) -> None:
    run(meta.super_execute("CREATE TABLE public.agent_turns(id int PRIMARY KEY)"))
    run(meta.super_execute("INSERT INTO public.agent_turns VALUES(1)"))


@pytest.mark.req("16:SEP-2.3")
@pytest.mark.req("16:16-04")
@pytest.mark.parametrize("role", ["server", "worker"])
@pytest.mark.parametrize("foreign", [True, False], ids=["zens_signature", "different_empty_db"])
def test_mismatched_admin_dsn_rejected_without_writes(
    meta_cluster: MetaCluster, role: str, foreign: bool
) -> None:
    with (
        meta_cluster.database(NS_OWNER) as runtime,
        meta_cluster.database(meta_cluster.superuser) as wrong,
    ):
        if foreign:
            mark_foreign_database(wrong)
        assert no_df_schema(runtime) and no_df_schema(wrong)
        env = base_env(db_url=runtime.app_dsn, admin_url=wrong.owner_dsn)
        outcome = run_boot(role, env)
        assert outcome.code == 78, outcome.output
        assert "startup_selfcheck_failed check=2" in outcome.stderr
        reason = "looks_like_zens_database" if foreign else "db_target_mismatch"
        assert f"DF_DB_ADMIN_URL: {reason}" in outcome.stderr
        assert no_df_schema(runtime) and no_df_schema(wrong)
        if foreign:
            assert run(wrong.owner_fetch("SELECT id FROM public.agent_turns"))[0]["id"] == 1


@pytest.mark.req("16:SEP-2.3")
def test_standalone_migrate_rejects_foreign_database(meta_cluster: MetaCluster) -> None:
    with meta_cluster.database(meta_cluster.superuser) as wrong:
        mark_foreign_database(wrong)
        with pytest.raises(SelfCheckFailed, match="zens_signature_table"):
            run(migrate.migrate(wrong.owner_secret, "0.1.0-test"))
        assert no_df_schema(wrong)


@pytest.mark.req("16:SEP-2.3")
def test_distinct_valid_roles_same_database_boot_and_reboot(ns_empty_db: MetaDb) -> None:
    env = base_env(db_url=ns_empty_db.app_dsn, admin_url=ns_empty_db.owner_dsn)
    assert no_df_schema(ns_empty_db)
    for role in ("server", "worker", "server"):
        outcome = run_boot(role, env)
        assert (outcome.code, outcome.stdout.strip()) == (0, "booted"), outcome.output
    assert not no_df_schema(ns_empty_db)
