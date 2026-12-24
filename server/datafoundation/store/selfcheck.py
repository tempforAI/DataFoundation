"""分离自检第 2、3 条与应用角色检查(16 §4.3;14 §3.6 第 7、8 条;15:S-08)。

在 `DF_DB_URL` 的连接上执行,早于迁移与任何业务访问;连接池的每条新连接也执行一遍(16 §4.3
「元数据库断线重连后重做 ②③」,挂在 `Database.open(on_new_connection=...)`)。

只看表名、角色属性与版本号字面量,不读主程序任何业务数据(16 §4.3 末条)。
"""

from __future__ import annotations

import re
import secrets

from datafoundation.store.db import Database, Tx
from datafoundation.store.errors import DatabaseUnavailable, StoreError

# 16 §4.3 第 2 条 ②:主程序特征表。14-11 另举 `records`,但 `records` 太常见(客户自有库也可能有),
# 按 16 的清单判定,`agent_turns` 已覆盖 14-11 的用例【假设,见 docs/progress/P1-03.md】。
ZENS_SIGNATURE_TABLES = ("ext_installations", "agent_turns", "record_history")
ZENS_BASELINE_VERSION = re.compile(r"^[0-9]{4}_[a-z0-9_]+$")  # 形如 0001_tenancy(主程序契约§14.1.1)
ZENS_APP_ROLE = "zens_app"
_SYSTEM_SCHEMAS = ("pg_catalog", "information_schema", "pg_toast")


class SelfCheckFailed(Exception):
    """分离自检不过。`check` 为 16 §4.3 的编号;消息不含连接串、主机名(16-04)。"""

    def __init__(self, check: int, reason: str) -> None:
        super().__init__(f"startup_selfcheck_failed check={check} reason={reason}")
        self.check = check
        self.reason = reason


async def check_database_identity(tx: Tx) -> None:
    """第 2 条:连上的库不是主程序的库,且不是别人的非空库。"""
    if await _has_zens_migration_versions(tx):
        raise SelfCheckFailed(2, "zens_schema_migrations")
    signature = await tx.fetchval(
        """SELECT count(*) FROM pg_catalog.pg_class AS c
             JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
            WHERE c.relname = ANY($1::text[]) AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
              AND n.nspname <> ALL($2::text[])""",
        list(ZENS_SIGNATURE_TABLES),
        list(_SYSTEM_SCHEMAS),
    )
    if signature:
        raise SelfCheckFailed(2, "zens_signature_table")
    row = await tx.fetchrow(
        """SELECT
             EXISTS (SELECT 1 FROM pg_catalog.pg_class AS c
                       JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
                      WHERE c.relkind IN ('r', 'p') AND n.nspname <> ALL($1::text[])
                        AND n.nspname NOT LIKE 'pg_temp_%') AS non_empty,
             EXISTS (SELECT 1 FROM pg_catalog.pg_class AS c
                       JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
                      WHERE n.nspname = 'df' AND c.relname = 'df_schema_migrations'
                        AND c.relkind = 'r') AS has_marker""",
        list(_SYSTEM_SCHEMAS),
    )
    if row is None:
        raise SelfCheckFailed(2, "catalog_unreadable")
    if row["non_empty"] and not row["has_marker"]:
        raise SelfCheckFailed(2, "foreign_non_empty_database")


async def _has_zens_migration_versions(tx: Tx) -> bool:
    """②①:存在 `schema_migrations` 且其中有形如 `0001_tenancy` 的版本号。

    表在但读不了(无权限、列名不同)时按「像主程序库」处理:数据基座自己的库里根本不会有这张表
    (05-17),读不了说明是别人的库,宁可拒绝启动【假设】。"""
    tables = await tx.fetch(
        """SELECT n.nspname,
                  pg_catalog.has_table_privilege(c.oid, 'SELECT') AS readable,
                  EXISTS (SELECT 1 FROM pg_catalog.pg_attribute AS a
                           WHERE a.attrelid = c.oid AND a.attname = 'version'
                             AND NOT a.attisdropped) AS has_version
             FROM pg_catalog.pg_class AS c
             JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
            WHERE c.relname = 'schema_migrations' AND c.relkind IN ('r', 'p', 'v')
              AND n.nspname <> ALL($1::text[])""",
        list(_SYSTEM_SCHEMAS),
    )
    for row in tables:
        if not (row["readable"] and row["has_version"]):
            return True
        schema = str(row["nspname"]).replace('"', '""')
        versions = await tx.fetch(
            f'SELECT version::text AS v FROM "{schema}".schema_migrations'  # noqa: S608 -- 模式名来自系统目录并已转义
        )
        if any(ZENS_BASELINE_VERSION.match(str(v["v"])) for v in versions):
            return True
    return False


async def check_role(tx: Tx) -> None:
    """第 3 条:当前账号不是超级用户、没有 BYPASSRLS、不是 zens_app 也不是其成员(15:S-08)。"""
    row = await tx.fetchrow(
        """SELECT r.rolsuper, r.rolbypassrls, current_user::text AS name
             FROM pg_catalog.pg_roles AS r WHERE r.rolname = current_user"""
    )
    if row is None:
        raise SelfCheckFailed(3, "role_unknown")
    if row["rolsuper"]:
        raise SelfCheckFailed(3, "superuser")
    if row["rolbypassrls"]:
        raise SelfCheckFailed(3, "bypassrls")
    if row["name"] == ZENS_APP_ROLE:
        raise SelfCheckFailed(3, "zens_app")
    zens_exists = await tx.fetchval(
        "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = $1)", ZENS_APP_ROLE
    )
    if zens_exists and await tx.fetchval(
        "SELECT pg_catalog.pg_has_role(current_user, $1, 'MEMBER')", ZENS_APP_ROLE
    ):
        raise SelfCheckFailed(3, "zens_app_member")


async def check_connection(tx: Tx) -> None:
    """连接池每条新连接执行:第 2、3 条。"""
    await check_role(tx)
    await check_database_identity(tx)


async def check_admin_connection(tx: Tx, runtime_db: Database | None = None) -> None:
    """在同一管理员物理连接与事务上,于任何迁移 DDL 前验证目标库。

    管理账号合法拥有迁移权限,故只执行数据库身份自检②,不套用运行期账号的③。
    启动时另用已通过②③的运行池证明两个凭据连的是同一个实际数据库,而非仅比较 DSN。
    """
    try:
        await check_database_identity(tx)
        if runtime_db is not None:
            async with runtime_db.platform() as runtime_tx:
                await _confirm_same_database(runtime_tx, tx)
    except DatabaseUnavailable:
        raise
    except StoreError:
        raise SelfCheckFailed(2, "admin_target_unverifiable") from None


async def _confirm_same_database(runtime_tx: Tx, admin_tx: Tx) -> None:
    """事务级咨询锁按实际数据库隔离;随机双挑战无需超管权限、无持久写入。

    runtime 必须取得两把随机锁,而 admin 在其自身尚未结束的事务内均无法取得:
    同实例不同库,或不同实例上同名库,都不会共享这两个锁。任何不能证实的结果均拒绝。
    两个事务结束自动释放锁,且不会碰迁移锁或业务记录。
    """
    for _ in range(2):
        key = secrets.randbits(63)
        held = await runtime_tx.fetchval("SELECT pg_try_advisory_xact_lock($1::bigint)", key)
        if held is not True:
            raise SelfCheckFailed(2, "admin_target_unverifiable")
        available = await admin_tx.fetchval("SELECT pg_try_advisory_xact_lock($1::bigint)", key)
        if available is True:
            raise SelfCheckFailed(2, "admin_target_mismatch")
        if available is not False:
            raise SelfCheckFailed(2, "admin_target_unverifiable")
