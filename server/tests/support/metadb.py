"""元数据库集成测试的库与账号夹具(17 §2.3「元数据库与行级安全」;P1-03)。

依赖容器 meta-pg(pgvector/pgvector:pg16)只给一个超级用户 `df_test`。这里按 14 §2.4
`01-app-role.sh` 的口径在其上造出部署形态:

- `df_app`:LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS(运行期账号,集群级,一次建好);
- 两种属主:超级用户 `df_test` 本身(自带元数据库的 compose 形态,`POSTGRES_USER` 是超级用户),
  与非超级用户 `df_owner_ns`(LOGIN CREATEROLE,客户自备 Postgres 的形态,14 §2.4 末段);
  两者都 `GRANT df_app TO <属主> WITH INHERIT FALSE, SET TRUE`(PG16 起成员关系要显式给 SET,
  否则 05 §11 检查 (d) 的 `SET LOCAL ROLE df_app` 失败);
- 每个用例一个新库(属主为上述之一),按需 `CREATE EXTENSION vector`(05-15 测「没有 pgvector」)。

口令每次测试会话随机生成,只在内存里;库名带随机后缀,用例结束即删。
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import asyncpg

from datafoundation.config import Secret

APP_ROLE = "df_app"
NS_OWNER = "df_owner_ns"


def run[R](coro: Awaitable[R]) -> R:
    async def wrapper() -> R:
        return await coro

    return asyncio.run(wrapper())


def with_credentials(dsn: str, user: str, password: str, database: str | None = None) -> str:
    parts = urlsplit(dsn)
    host = parts.hostname or "127.0.0.1"
    netloc = f"{quote(user)}:{quote(password)}@{host}:{parts.port or 5432}"
    path = f"/{database}" if database is not None else parts.path
    return urlunsplit((parts.scheme, netloc, path, "", ""))


@dataclass
class MetaDb:
    """一个测试库:`owner_dsn` 以属主连接(迁移执行器用),`app_dsn` 以 df_app 连接。"""

    name: str
    owner: str
    owner_dsn: str
    app_dsn: str
    super_dsn: str

    @property
    def owner_secret(self) -> Secret:
        return Secret(self.owner_dsn)

    @property
    def app_secret(self) -> Secret:
        return Secret(self.app_dsn)

    async def super_execute(self, sql: str, *args: Any) -> Any:
        conn = await asyncpg.connect(self.super_dsn)
        try:
            return await conn.fetch(sql, *args)
        finally:
            await conn.close()

    async def owner_fetch(self, sql: str, *args: Any) -> list[Any]:
        conn = await asyncpg.connect(self.owner_dsn)
        try:
            return list(await conn.fetch(sql, *args))
        finally:
            await conn.close()

    async def app_fetch(self, sql: str, *args: Any) -> list[Any]:
        conn = await asyncpg.connect(self.app_dsn)
        try:
            return list(await conn.fetch(sql, *args))
        finally:
            await conn.close()


class MetaCluster:
    """meta-pg 上的账号与库管理。账号是集群级的,整个会话只建一次。"""

    def __init__(self, superuser_dsn: str) -> None:
        self.superuser_dsn = superuser_dsn
        self.superuser = urlsplit(superuser_dsn).username or "df_test"
        self.app_password = secrets.token_hex(16)
        self.owner_password = secrets.token_hex(16)
        run(self._ensure_roles())

    async def _ensure_roles(self) -> None:
        conn = await asyncpg.connect(self.superuser_dsn)
        try:
            for role, attrs, password in (
                (
                    APP_ROLE,
                    "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS",
                    self.app_password,
                ),
                (
                    NS_OWNER,
                    "LOGIN NOSUPERUSER CREATEROLE NOCREATEDB NOBYPASSRLS",
                    self.owner_password,
                ),
            ):
                exists = await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", role)
                verb = "ALTER" if exists else "CREATE"
                await conn.execute(f"{verb} ROLE {role} {attrs} PASSWORD '{password}'")
            for owner in (NS_OWNER, self.superuser):
                await conn.execute(f"GRANT {APP_ROLE} TO {owner} WITH INHERIT FALSE, SET TRUE")
        finally:
            await conn.close()

    def owner_password_for(self, owner: str) -> str:
        if owner == NS_OWNER:
            return self.owner_password
        return urlsplit(self.superuser_dsn).password or ""

    @contextmanager
    def database(self, owner: str, *, vector: bool = True) -> Iterator[MetaDb]:
        name = "p103_" + secrets.token_hex(6)
        run(self._create(name, owner, vector))
        db = MetaDb(
            name=name,
            owner=owner,
            owner_dsn=with_credentials(
                self.superuser_dsn, owner, self.owner_password_for(owner), name
            ),
            app_dsn=with_credentials(self.superuser_dsn, APP_ROLE, self.app_password, name),
            super_dsn=with_credentials(
                self.superuser_dsn, self.superuser, self.owner_password_for(self.superuser), name
            ),
        )
        try:
            yield db
        finally:
            run(self._drop(name))

    async def _create(self, name: str, owner: str, vector: bool) -> None:
        conn = await asyncpg.connect(self.superuser_dsn)
        try:
            await conn.execute(f'CREATE DATABASE "{name}" OWNER {owner}')
        finally:
            await conn.close()
        # 14 §2.4 01-app-role.sh 的库级部分(由属主或 DBA 在初始化时执行)
        db_dsn = with_credentials(
            self.superuser_dsn, self.superuser, self.owner_password_for(self.superuser), name
        )
        conn = await asyncpg.connect(db_dsn)
        try:
            await conn.execute(f'REVOKE ALL ON DATABASE "{name}" FROM PUBLIC')
            await conn.execute(f'GRANT CONNECT ON DATABASE "{name}" TO {APP_ROLE}')
            await conn.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
            if vector:
                await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        finally:
            await conn.close()

    async def _drop(self, name: str) -> None:
        conn = await asyncpg.connect(self.superuser_dsn)
        try:
            await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            await conn.close()


def owners(cluster: MetaCluster) -> list[str]:
    return [cluster.superuser, NS_OWNER]


AsyncFn = Callable[[], Awaitable[None]]
