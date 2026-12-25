"""元数据库连接与租户事务(05 §1.2–§1.5;16:SEP-2.2)。

**本文件是产品代码里唯一构造元数据库连接池的地方**(`asyncpg.create_pool`);迁移执行器的单连接在
`store/migrate.py`。其余模块只拿到 `Database` 与 `Tx`,看不到驱动对象(架构守卫 `pg-connect`)。

租户上下文(05 §1.4):
- 一律在事务里 `SELECT set_config('app.tenant_id', $1, true)`(事务级,提交或回滚即失效),
  **禁止会话级 SET**:连接池里的连接会被下一个请求复用,会话级设置会把租户带过去。
- `app.tenant_id` 这个名字只在本文件出现(架构守卫 `tenant-setting`)。
- 平台级操作(列租户、认领任务、按会话找租户)不设租户,走 `platform()` + 05 §1.5 的特权函数。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any, Literal, cast
from uuid import UUID

import asyncpg

from datafoundation.config import Secret
from datafoundation.store.errors import translate

Row = Mapping[str, Any]
ConnectionHook = Callable[["Tx"], Awaitable[None]]

_SET_TENANT = "SELECT set_config('app.tenant_id', $1, true)"


class Tx:
    """一个事务里的连接。只暴露执行方法;驱动异常统一转成 `store.errors` 里的类型。"""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    async def execute(self, sql: str, *args: Any) -> str:
        try:
            return cast(str, await self._conn.execute(sql, *args))
        except Exception as exc:
            raise translate(exc) from exc

    async def executemany(self, sql: str, args: Sequence[Sequence[Any]]) -> None:
        try:
            await self._conn.executemany(sql, args)
        except Exception as exc:
            raise translate(exc) from exc

    async def fetch(self, sql: str, *args: Any) -> list[Row]:
        try:
            return cast(list[Row], await self._conn.fetch(sql, *args))
        except Exception as exc:
            raise translate(exc) from exc

    async def fetchrow(self, sql: str, *args: Any) -> Row | None:
        try:
            return cast(Row | None, await self._conn.fetchrow(sql, *args))
        except Exception as exc:
            raise translate(exc) from exc

    async def fetchval(self, sql: str, *args: Any) -> Any:
        try:
            return await self._conn.fetchval(sql, *args)
        except Exception as exc:
            raise translate(exc) from exc


class Database:
    """运行期连接池(`DF_DB_URL`,应用角色 `df_app`)。"""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    @classmethod
    async def open(
        cls,
        dsn: Secret,
        *,
        max_size: int,
        application_name: str,
        on_new_connection: ConnectionHook | None = None,
    ) -> Database:
        """建池。`on_new_connection` 在**每条新建的物理连接**上执行(含断线重连后新建的连接),
        分离自检第 2、3 条挂在这里,满足 16 §4.3「断线重连后重做 ②③」。"""

        async def init(conn: Any) -> None:
            if on_new_connection is not None:
                await on_new_connection(Tx(conn))

        try:
            pool = await asyncpg.create_pool(
                dsn=dsn.reveal(),
                min_size=1,
                max_size=max_size,
                init=init,
                server_settings={"application_name": application_name},
                command_timeout=60,
            )
        except Exception as exc:
            raise translate(exc) from exc
        return cls(pool)

    async def close(self) -> None:
        await self._pool.close()

    def terminate(self) -> None:
        self._pool.terminate()

    @asynccontextmanager
    async def in_tenant(
        self, tenant_id: UUID, *, isolation: Literal["repeatable_read"] | None = None
    ) -> AsyncIterator[Tx]:
        """租户事务:行级安全以 `tenant_id` 生效(05 §1.4)。"""
        transaction = (
            self._transaction() if isolation is None else self._transaction(isolation=isolation)
        )
        async with transaction as tx:
            await tx.execute(_SET_TENANT, str(tenant_id))
            yield tx

    @asynccontextmanager
    async def platform(self) -> AsyncIterator[Tx]:
        """不带租户上下文的事务:只能碰平台表与特权函数(05 §1.5);碰租户表会报错(检查 d)。"""
        async with self._transaction() as tx:
            yield tx

    @asynccontextmanager
    async def _transaction(
        self, *, isolation: Literal["repeatable_read"] | None = None
    ) -> AsyncIterator[Tx]:
        conn = await _guard(self._pool.acquire())
        try:
            # Start the actual isolation before set_config; RR is not read-only
            # because the canonical policy loader obtains tenant FOR SHARE.
            transaction = (
                conn.transaction() if isolation is None else conn.transaction(isolation=isolation)
            )
            await _guard(transaction.start())
            try:
                yield Tx(conn)
            except BaseException:
                await _guard(transaction.rollback())
                raise
            await _guard(transaction.commit())
        finally:
            await self._pool.release(conn)


async def _guard(awaitable: Awaitable[Any]) -> Any:
    """只翻译驱动自己的异常;事务体里业务代码抛的异常原样传出。"""
    try:
        return await awaitable
    except Exception as exc:
        raise translate(exc) from exc
