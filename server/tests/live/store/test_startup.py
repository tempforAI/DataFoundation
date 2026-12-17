"""启动自检与启动校验连真库(16 §4.3;14 §3.6 第 7–9 条)。

覆盖 SEP-2.3、SEP-2.4、16-04、14-11、14-12、15 D-02。

拒绝用例走真实入口(`df-server` / `df-worker` 的 main),放行用例走完整的 `startup.boot`(不起 HTTP)。
所有拒绝用例都断言:输出里没有口令、主机、端口、库名(16-04)。
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from collections.abc import Iterator
from urllib.parse import urlsplit

import pytest

from datafoundation.config import Secret
from datafoundation.startup import ConnectionSelfCheck
from datafoundation.store import Database
from tests.support.bootproc import run_boot
from tests.support.env import base_env, random_key
from tests.support.metadb import MetaCluster, MetaDb, run, with_credentials
from tests.support.proc import Outcome, run_entry

pytestmark = pytest.mark.live
ROLES = ("server", "worker")


def env_for(meta: MetaDb, app_dsn: str | None = None, **overrides: str) -> dict[str, str]:
    return base_env(db_url=app_dsn or meta.app_dsn, admin_url=meta.owner_dsn, **overrides)


def assert_quiet(outcome: Outcome, *dsns: str) -> None:
    """16-04:拒绝时输出不含连接串、口令、主机名(与端口)、库名。"""
    for dsn in dsns:
        parts = urlsplit(dsn)
        for secret in (
            dsn,
            parts.password,
            f"{parts.hostname}:{parts.port}",
            parts.path.strip("/"),
        ):
            if secret:
                assert secret not in outcome.output


def assert_selfcheck(outcome: Outcome, check: int, *dsns: str) -> None:
    assert outcome.code == 78, outcome.output
    assert f"startup_selfcheck_failed check={check}" in outcome.stderr.splitlines()
    assert_quiet(outcome, *dsns)


@pytest.fixture
def zens_like_db(request: pytest.FixtureRequest, meta_cluster: MetaCluster) -> Iterator[MetaDb]:
    with meta_cluster.database(meta_cluster.superuser, vector=False) as meta:
        for statement in str(request.param).split(";"):
            run(meta.super_execute(statement))
        run(meta.super_execute("GRANT USAGE ON SCHEMA public TO df_app"))
        yield meta


ZENS_SHAPES = {
    "zens_migrations": "CREATE TABLE public.schema_migrations (version text PRIMARY KEY);"
    "INSERT INTO public.schema_migrations VALUES ('0001_tenancy');"
    "GRANT SELECT ON public.schema_migrations TO df_app",
    "signature_table": "CREATE TABLE public.agent_turns (id int);"
    "CREATE TABLE public.records (id int)",
    "foreign_non_empty": "CREATE TABLE public.customers (id int)",
}


@pytest.mark.req("16:SEP-2.3")
@pytest.mark.req("16:16-04")
@pytest.mark.req("14:14-11")
@pytest.mark.parametrize(
    "zens_like_db", list(ZENS_SHAPES.values()), ids=list(ZENS_SHAPES), indirect=True
)
@pytest.mark.parametrize("role", ROLES)
def test_database_that_is_not_ours_is_refused(zens_like_db: MetaDb, role: str) -> None:
    outcome = run_entry(role, env_for(zens_like_db))
    assert_selfcheck(outcome, 2, zens_like_db.app_dsn, zens_like_db.owner_dsn)
    tables = run(zens_like_db.owner_fetch("SELECT to_regclass('df.df_schema_migrations') AS t"))
    assert tables[0]["t"] is None  # 没有在别人的库里建任何东西


@pytest.mark.req("16:SEP-2.3")
@pytest.mark.req("16:16-04")
@pytest.mark.req("05:05-01")
def test_clean_empty_database_boots_server_then_worker(ns_empty_db: MetaDb) -> None:
    env = env_for(ns_empty_db)
    server = run_boot("server", env)
    assert (server.code, server.stdout.strip()) == (0, "booted"), server.output
    worker = run_boot("worker", env)  # 已初始化的库
    assert (worker.code, worker.stdout.strip()) == (0, "booted"), worker.output
    again = run_boot("server", env)
    assert again.code == 0, again.output


@pytest.fixture
def strong_role(request: pytest.FixtureRequest, migrated_db: MetaDb) -> Iterator[str]:
    """运行期账号换成越权的形态:超级用户、带 BYPASSRLS、是 zens_app 的成员(16 §4.3 第 3 条)。"""
    name = "p103_" + secrets.token_hex(4)
    password = secrets.token_hex(12)
    attrs = {"superuser": "SUPERUSER", "bypassrls": "BYPASSRLS", "zens_member": ""}[request.param]
    run(migrated_db.super_execute(f"CREATE ROLE {name} LOGIN {attrs} PASSWORD '{password}'"))
    run(migrated_db.super_execute(f'GRANT CONNECT ON DATABASE "{migrated_db.name}" TO {name}'))
    if request.param == "zens_member":
        run(
            migrated_db.super_execute(
                "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'zens_app')"
                " THEN CREATE ROLE zens_app NOLOGIN; END IF; END$$"
            )
        )
        run(migrated_db.super_execute(f"GRANT zens_app TO {name}"))
    try:
        yield with_credentials(migrated_db.app_dsn, name, password, migrated_db.name)
    finally:
        run(migrated_db.super_execute(f'REVOKE ALL ON DATABASE "{migrated_db.name}" FROM {name}'))
        run(migrated_db.super_execute(f"DROP ROLE {name}"))


@pytest.mark.req("16:SEP-2.4")
@pytest.mark.req("16:16-04")
@pytest.mark.req("14:14-08")
@pytest.mark.parametrize("strong_role", ["superuser", "bypassrls", "zens_member"], indirect=True)
@pytest.mark.parametrize("role", ROLES)
def test_too_strong_runtime_role_is_refused(
    migrated_db: MetaDb, strong_role: str, role: str
) -> None:
    outcome = run_entry(role, env_for(migrated_db, strong_role))
    assert_selfcheck(outcome, 3, strong_role, migrated_db.owner_dsn)


@pytest.mark.req("14:14-12")
@pytest.mark.req("15:D-02")
def test_wrong_master_key_is_refused_without_touching_the_database(ns_empty_db: MetaDb) -> None:
    key = random_key()
    first = run_boot("server", env_for(ns_empty_db, DF_MASTER_KEY=key))
    assert first.code == 0, first.output
    snapshot_sql = (
        "SELECT (SELECT md5(string_agg(t::text, ',' ORDER BY name))"
        " FROM df.platform_secrets t) AS s,"
        " (SELECT count(*) FROM df.df_schema_migrations) AS m"
    )
    before = run(ns_empty_db.owner_fetch(snapshot_sql))
    wrong = random_key()
    for role in ROLES:
        outcome = run_boot(role, env_for(ns_empty_db, DF_MASTER_KEY=wrong))
        assert outcome.code == 1
        assert "DF_MASTER_KEY: master_key_mismatch" in outcome.stderr.splitlines()
        assert wrong not in outcome.output and key not in outcome.output
    assert run(ns_empty_db.owner_fetch(snapshot_sql)) == before
    rotated = run_boot(
        "server", env_for(ns_empty_db, DF_MASTER_KEY=wrong, DF_MASTER_KEY_PREVIOUS=key)
    )
    assert rotated.code == 0, rotated.output  # 轮换期间旧密钥仍能解开金丝雀(15 §4.5)


@pytest.mark.req("16:SEP-2.4")
def test_selfcheck_reruns_on_reconnect(migrated_db: MetaDb) -> None:
    """16 §4.3:元数据库断线重连后重做第 2、3 条。

    账号在运行中被改成 BYPASSRLS,断线后新建的连接即触发。"""
    name = "p103_" + secrets.token_hex(4)
    password = secrets.token_hex(12)
    fatal: list[int] = []

    async def body() -> None:
        await migrated_db.super_execute(f"CREATE ROLE {name} LOGIN PASSWORD '{password}'")
        await migrated_db.super_execute(f'GRANT CONNECT ON DATABASE "{migrated_db.name}" TO {name}')
        dsn = with_credentials(migrated_db.app_dsn, name, password, migrated_db.name)
        hook = ConnectionSelfCheck(on_fatal=fatal.append)
        db = await Database.open(
            Secret(dsn), max_size=1, application_name="df-test", on_new_connection=hook
        )
        hook.started = True
        try:
            await migrated_db.super_execute(f"ALTER ROLE {name} BYPASSRLS")
            await migrated_db.super_execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = $1", name
            )
            # 被断开的那条连接可能还在池里:第一次取用先因断线失败,随后的取用才新建连接并触发自检。
            for _ in range(20):
                with contextlib.suppress(Exception):
                    async with db.platform() as tx:
                        await tx.fetchval("SELECT 1")
                if fatal:
                    break
                await asyncio.sleep(0.05)
        finally:
            db.terminate()
            await migrated_db.super_execute(
                f'REVOKE ALL ON DATABASE "{migrated_db.name}" FROM {name}'
            )
            await migrated_db.super_execute(f"DROP ROLE {name}")

    run(body())
    assert fatal and set(fatal) == {3}  # 连接池可能重试建连;生产里第一次即以 78 退出
