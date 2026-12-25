"""迁移执行器(05 §1.7、§11;14 §7.2;14-28、05-01/02/07)。

`df-server` 启动时以 `DF_DB_ADMIN_URL`(属主 `df_owner`)执行 `migrate()`;`df-worker` 只核对
(`verify()`),没到位就等,最多 10 分钟(`wait_until_current()`)。

一次执行 = 一个事务:
1. 取事务级咨询锁 `hashtextextended('df_migrate', 0)`(与 `df.advisory_key('df_migrate')` 同值;
   首次建库时那个函数还不存在,05 §1.7 第 2 步)——多实例同时启动只有一个在执行,其余在锁上等;
2. 建 `df` 模式与 `df.df_schema_migrations`(DDL 原样取自 05 §2.2 末,`sql/schema_migrations.sql`);
3. 摘要核对:库里每个已执行版本,程序内置同名文件的 SHA-256 必须相等;不等 → 拒绝,不执行任何迁移;
4. 库里有程序不认识的版本(降级)→ 拒绝;
5. 全部待执行文件按文件名顺序在**同一事务**里执行,每个插入一行;
6. 05 §11 可验证检查(`sql/selfcheck.sql`)在提交前执行,任一不过整体回滚。

拒绝启动的提示文字按 05 §1.7 第 3 步原文。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import asyncpg

from datafoundation.config import Secret
from datafoundation.store.db import Database, Tx
from datafoundation.store.errors import DatabaseUnavailable, translate
from datafoundation.store.selfcheck import SelfCheckFailed, check_admin_connection

log = logging.getLogger(__name__)

# 仓库与镜像里 server/ 的布局相同:server/migrations 与本包同属 server/(14 §2.1 runtime 阶段拷入)。
MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"
_SQL_DIR = Path(__file__).resolve().parent / "sql"
_VERSION = re.compile(r"^[0-9]{4}_[a-z0-9_]+$")
_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended('df_migrate', 0))"
WORKER_WAIT_SECONDS = 600  # 14 §7.2:df-worker 最多等 10 分钟


@dataclass(frozen=True)
class Migration:
    version: str  # 文件名去掉 .sql
    sha256: str  # 文件原始字节的 SHA-256
    sql: str


class MigrationError(Exception):
    """拒绝启动的迁移问题。`code`:digest_mismatch / downgrade / failed / pending。"""

    def __init__(self, code: str, message: str, version: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.version = version


def load_migrations(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    """读 `NNNN_<域>.sql`,按文件名排序。文件名不合规 → 程序包本身有问题,直接报错。"""
    found: list[Migration] = []
    for path in sorted(directory.glob("*.sql")):
        version = path.stem
        if not _VERSION.match(version):
            raise ValueError(f"迁移文件名不合规:{path.name}")
        raw = path.read_bytes()
        found.append(Migration(version, hashlib.sha256(raw).hexdigest(), raw.decode("utf-8")))
    return found


def _sql(name: str) -> str:
    return (_SQL_DIR / name).read_text(encoding="utf-8")


def mismatch_message(version: str) -> str:
    return f"数据库结构与程序版本不符:迁移 {version} 已被修改,请重建数据库或执行升级脚本"


def downgrade_message(version: str) -> str:
    return f"数据库结构与程序版本不符:数据库含程序不认识的迁移 {version}(数据库比程序新,不支持降级)"


@dataclass(frozen=True)
class MigrationReport:
    applied: tuple[str, ...]
    current: tuple[str, ...]


async def _connect(dsn: Secret, application_name: str) -> Any:
    try:
        return await asyncpg.connect(
            dsn=dsn.reveal(),
            server_settings={"application_name": application_name},
            command_timeout=None,
        )
    except Exception as exc:
        raise translate(exc) from exc


async def _applied(conn: Any) -> dict[str, str]:
    exists = await conn.fetchval(
        "SELECT to_regclass('df.df_schema_migrations') IS NOT NULL"
        " FROM pg_catalog.pg_namespace WHERE nspname = 'df'"
    )
    if not exists:
        return {}
    rows = await conn.fetch("SELECT version, sha256 FROM df.df_schema_migrations ORDER BY version")
    return {str(r["version"]): str(r["sha256"]) for r in rows}


def _compare(applied: dict[str, str], files: list[Migration]) -> list[Migration]:
    """第 3、4 步:摘要核对与降级判断;返回待执行的文件。"""
    known = {m.version: m for m in files}
    for version in sorted(applied):
        if version not in known:
            raise MigrationError("downgrade", downgrade_message(version), version)
    for version, digest in sorted(applied.items()):
        if known[version].sha256 != digest:
            raise MigrationError("digest_mismatch", mismatch_message(version), version)
    return [m for m in files if m.version not in applied]


async def migrate(
    admin_dsn: Secret,
    app_version: str,
    files: list[Migration] | None = None,
    *,
    application_name: str = "df-migrate",
    runtime_db: Database | None = None,
) -> MigrationReport:
    """执行待执行的迁移(05 §1.7 第 1–6 步)。失败抛 MigrationError,库里不留任何改动。"""
    files = load_migrations() if files is None else files
    conn = await _connect(admin_dsn, application_name)
    try:
        async with conn.transaction():
            await check_admin_connection(Tx(conn), runtime_db)
            await conn.execute(_LOCK)
            await conn.execute("CREATE SCHEMA IF NOT EXISTS df")
            await conn.execute(_sql("schema_migrations.sql"))
            pending = _compare(await _applied(conn), files)
            for migration in pending:
                await _apply(conn, migration, app_version)
            if pending:
                await _run_selfcheck(conn)
            current = tuple(sorted((await _applied(conn)).keys()))
    except (MigrationError, SelfCheckFailed):
        raise
    except asyncpg.PostgresError as exc:
        # 迁移里的 RAISE EXCEPTION(角色断言、§11 检查)文本是我们自己写的,不含连接信息,可以记。
        raise MigrationError("failed", f"迁移失败:{exc.__class__.__name__}: {exc}") from exc
    except Exception as exc:
        raise translate(exc) from exc
    finally:
        await conn.close()
    if pending:
        log.info("migrations.applied", extra={"versions": [m.version for m in pending]})
    return MigrationReport(tuple(m.version for m in pending), current)


async def _apply(conn: Any, migration: Migration, app_version: str) -> None:
    try:
        await conn.execute(migration.sql)
    except asyncpg.PostgresError as exc:
        raise MigrationError(
            "failed", f"迁移 {migration.version} 失败:{exc}", migration.version
        ) from exc
    await conn.execute(
        "INSERT INTO df.df_schema_migrations (version, sha256, app_version) VALUES ($1, $2, $3)",
        migration.version,
        migration.sha256,
        app_version,
    )


async def _run_selfcheck(conn: Any) -> None:
    try:
        await conn.execute(_sql("selfcheck.sql"))
    except asyncpg.PostgresError as exc:
        raise MigrationError("failed", f"迁移后检查失败:{exc}") from exc


async def run_selfcheck(admin_dsn: Secret, *, runtime_db: Database | None = None) -> None:
    """`df-admin selftest db` 与期闸门复跑 05 §11(只读:在事务里跑完即回滚)。"""
    conn = await _connect(admin_dsn, "df-selftest")
    try:
        transaction = conn.transaction()
        await transaction.start()
        try:
            await check_admin_connection(Tx(conn), runtime_db)
            await _run_selfcheck(conn)
        finally:
            await transaction.rollback()
    finally:
        await conn.close()


async def verify(
    dsn: Secret,
    files: list[Migration] | None = None,
    *,
    runtime_db: Database | None = None,
) -> list[str]:
    """只核对不执行(df-worker、/readyz、`df-admin migrate --check`):返回待执行版本。

    以运行期账号连接时读不到 `df_schema_migrations`(df_app 无权限,05 §2.2),所以这里要用
    `DF_DB_ADMIN_URL`;摘要不符或降级同样抛 MigrationError。"""
    files = load_migrations() if files is None else files
    conn = await _connect(dsn, "df-migrate-check")
    try:
        try:
            async with conn.transaction():
                await check_admin_connection(Tx(conn), runtime_db)
                pending = _compare(await _applied(conn), files)
        except asyncpg.PostgresError as exc:
            raise translate(exc) from exc
    finally:
        await conn.close()
    return [m.version for m in pending]


async def wait_until_current(
    admin_dsn: Secret,
    files: list[Migration] | None = None,
    *,
    timeout: float = WORKER_WAIT_SECONDS,
    interval: float = 5.0,
    runtime_db: Database | None = None,
) -> None:
    """df-worker:等 df-server 把迁移执行完;超时抛 MigrationError('pending')(14 §7.2)。"""
    deadline = time.monotonic() + timeout
    while True:
        try:
            pending = await verify(admin_dsn, files, runtime_db=runtime_db)
        except DatabaseUnavailable:
            pending = ["(unreachable)"]
        if not pending:
            return
        if time.monotonic() >= deadline:
            raise MigrationError("pending", "迁移未到位:等待 df-server 执行迁移超时")
        log.info("migrations.waiting", extra={"pending": len(pending)})
        await asyncio.sleep(interval)
