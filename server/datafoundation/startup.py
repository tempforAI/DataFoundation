"""启动校验与就绪探针(14 §3.6、§8.1;16 §4.3)。

`df-server`、`df-worker` 在接受请求或认领任务**之前**按下面的顺序走一遍,任一步不过即退出:

1. 分离自检 ①(进程环境无 `ZENS_*`)、④(主程序地址不是数据库地址)。
   不过:退出码 78,`startup_selfcheck_failed check=<n>`。
2. 配置校验 14 §3.6 第 1–6、12、13 条(`config.load_settings`),问题一次列全。
   不过:退出码 1,每行「变量名: 原因」。
3. 建运行期连接池;**每条新连接**上做分离自检 ②③(16 §4.3 断线重连后重做)。
   不可连:退出码 1 `db_unreachable`;自检不过:78。
4. df-server 执行迁移(05 §1.7);df-worker 只核对并最多等 10 分钟(14 §7.2)。不过:退出码 1。
5. 主密钥金丝雀(第 9 条);数据子目录(第 10 条);扩展目录与锁文件(第 11 条)。不过:退出码 1。

输出只写检查编号、变量名与原因,不打印连接串、口令、主机名、路径(16 §4.3、14-08、15 T-10)。
退出码 78 是《16》【假设 A10】(sysexits 的 EX_CONFIG),配置问题用 1 与 `check-config` 一致。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import platform
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import datafoundation
from datafoundation.config import (
    SELFCHECK_VARIABLE,
    ConfigError,
    Role,
    Settings,
    load_settings,
    zens_env_present,
    zens_url_is_db,
)
from datafoundation.store import Database, DatabaseUnavailable, StoreError, Tx
from datafoundation.store.migrate import (
    MigrationError,
    migrate,
    verify,
    wait_until_current,
)
from datafoundation.store.sealing import MasterKeyMismatch, ensure_master_key_canary
from datafoundation.store.selfcheck import SelfCheckFailed, check_connection

EXIT_CONFIG = 1
EXIT_SELFCHECK = 78  # 《16》§4.3【假设 A10】
# 14 §2.1 构建阶段③:扩展装在镜像内固定目录(镜像环境变量 DF_DUCKDB_EXTENSION_DIR 的值,不进 .env)。
EXTENSION_DIR = Path("/opt/df/duckdb_extensions")
# 锁文件随扩展一起拷进镜像的位置【假设:14 只说「镜像内锁文件」,放在扩展目录根下最简单,P1-19 落地】。
EXTENSION_LOCK_NAME = "duckdb-extensions.lock"
WORKER_ALIVE_SECONDS = 90  # 14 §8.1

log = logging.getLogger("datafoundation.startup")


class StartupFailed(Exception):
    """启动校验不过:`lines` 是要写到标准错误的行(只有编号、变量名、原因)。"""

    def __init__(self, exit_code: int, lines: list[str]) -> None:
        super().__init__("; ".join(lines))
        self.exit_code = exit_code
        self.lines = lines


def selfcheck_failed(check: int, reason: str = "") -> StartupFailed:
    """16 §4.3 的日志行,加一行 14 §3.6 口径的「变量名: 失败标识」(第 7、8 条)。"""
    code = (
        "db_role_too_strong" if reason in ("superuser", "bypassrls") else "looks_like_zens_database"
    )
    return StartupFailed(
        EXIT_SELFCHECK,
        [
            f"startup_selfcheck_failed check={check}",
            f"{SELFCHECK_VARIABLE[check]}: {code}",
        ],
    )


# ------------------------------------------------------------------ 第 1、2 步:环境与配置


def preflight_env(env: Mapping[str, str]) -> None:
    """分离自检 ①④:不连库、不解析其余配置,最先做。"""
    if zens_env_present(env):
        raise selfcheck_failed(1)
    if zens_url_is_db(env):
        raise selfcheck_failed(4)


def load_or_fail(env: Mapping[str, str], role: Role) -> Settings:
    try:
        return load_settings(env, role)
    except ConfigError as exc:
        raise StartupFailed(EXIT_CONFIG, [f"{p.var}: {p.code}" for p in exc.problems]) from None


# ------------------------------------------------------------------ 第 3 步:连接与分离自检 ②③


@dataclass
class ConnectionSelfCheck:
    """挂在连接池 `on_new_connection` 上:每条新物理连接都重做 ②③。

    启动期间不过 → 抛 `SelfCheckFailed`,由 `open_database` 换成退出码 78;
    运行期间(断线重连后新建连接)不过 → 调 `on_fatal(check)`,缺省写日志后以 78 退出进程。
    """

    on_fatal: Callable[[int], None]
    started: bool = False

    async def __call__(self, tx: Tx) -> None:
        try:
            await check_connection(tx)
        except SelfCheckFailed as exc:
            if not self.started:
                raise
            self.on_fatal(exc.check)
            raise


def exit_on_selfcheck_failure(check: int) -> None:
    log.critical("startup_selfcheck_failed", extra={"check": check})
    for handler in logging.getLogger().handlers:
        handler.flush()
    os._exit(EXIT_SELFCHECK)


async def open_database(settings: Settings, role: Role, hook: ConnectionSelfCheck) -> Database:
    try:
        return await Database.open(
            settings.db_url,
            max_size=settings.db_pool_size,
            application_name=f"df-{role.name.lower()}",
            on_new_connection=hook,
        )
    except SelfCheckFailed as exc:
        raise selfcheck_failed(exc.check, exc.reason) from None
    except DatabaseUnavailable:
        raise StartupFailed(EXIT_CONFIG, ["DF_DB_URL: db_unreachable"]) from None


# ------------------------------------------------------------------ 第 4 步:迁移


async def migrate_or_wait(settings: Settings, role: Role, db: Database) -> None:
    try:
        if role is Role.SERVER:
            await migrate(settings.db_admin_url, datafoundation.__version__, runtime_db=db)
        else:
            await wait_until_current(settings.db_admin_url, runtime_db=db)
    except SelfCheckFailed as exc:
        code = {
            "admin_target_mismatch": "db_target_mismatch",
            "admin_target_unverifiable": "db_identity_unverifiable",
        }.get(exc.reason, "looks_like_zens_database")
        raise StartupFailed(
            EXIT_SELFCHECK,
            [f"startup_selfcheck_failed check={exc.check}", f"DF_DB_ADMIN_URL: {code}"],
        ) from None
    except MigrationError as exc:
        # 摘要不符、降级的提示文字是 05 §1.7 规定给运维看的,不含连接信息。
        raise StartupFailed(
            EXIT_CONFIG, [f"DF_DB_ADMIN_URL: migration_{exc.code}", str(exc)]
        ) from None
    except DatabaseUnavailable:
        raise StartupFailed(EXIT_CONFIG, ["DF_DB_ADMIN_URL: db_unreachable"]) from None


# ------------------------------------------------------------------ 第 5 步:主密钥、目录、扩展


async def check_master_key(db: Database, settings: Settings, *, create: bool = True) -> None:
    try:
        async with db.platform() as tx:
            created = await ensure_master_key_canary(
                tx,
                settings.master_key,
                settings.master_key_previous,
                create_missing=create,
            )
    except MasterKeyMismatch:
        raise StartupFailed(EXIT_CONFIG, ["DF_MASTER_KEY: master_key_mismatch"]) from None
    if created:
        log.info("master_key.canary_created")


def _subdirs(role: Role) -> dict[str, bool]:
    """子目录 → 本进程是否应可写(14 §2.2)。"""
    if role is Role.SERVER:
        return {"lake": False, "files": False, "incoming": True}
    if role is Role.WORKER:
        return {"lake": True, "files": True, "incoming": True, "tmp/worker": True}
    return {"lake": False, "files": False}


def _writable(directory: Path) -> bool:
    """真写一次:只读挂载、权限不足都算不可写(root 也绕不过只读挂载)。"""
    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".df-probe-"):
            return True
    except OSError:
        return False


def check_data_dirs(root: Path, role: Role, *, uid: int | None = None) -> str | None:
    """14 §3.6 第 10 条:返回失败类别或 None。属主应为本进程(镜像里 uid 10001,14 §2.2)。"""
    marker = root / "incoming" / ".df-restore-in-progress"
    if marker.exists() or marker.is_symlink():
        return "data_dir_invalid"
    owner = os.geteuid() if uid is None else uid
    for name, should_write in _subdirs(role).items():
        directory = root / name
        if not directory.is_dir() or directory.is_symlink():
            return "data_dir_invalid"
        if directory.stat().st_uid != owner:
            return "data_dir_invalid"
        writable = _writable(directory)
        if should_write and not writable:
            return "data_dir_invalid"
        if not should_write and writable:
            return "lake_not_readonly"
    return None


def extension_platform() -> str:
    """DuckDB 的平台名(`linux_amd64`、`linux_arm64`)【假设:镜像只出这两种 Linux 平台】。"""
    machine = platform.machine().lower()
    arch = {
        "x86_64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }.get(machine, machine)
    system = "linux" if sys.platform.startswith("linux") else sys.platform
    return f"{system}_{arch}"


def duckdb_version() -> str:
    from importlib.metadata import version

    return version("duckdb")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_extension_lock(lock: Path) -> dict[str, str] | None:
    """锁文件(14 §2.1 格式:`扩展名 版本 sha256 许可证`,`#` 开头为注释)→ {扩展名: sha256}。"""
    try:
        text = lock.read_text(encoding="utf-8")
    except OSError:
        return None
    entries: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) < 4 or len(parts[2]) != 64:
            return None
        entries[parts[0]] = parts[2].lower()
    return entries or None


def check_extensions(
    ext_dir: Path, *, version: str | None = None, plat: str | None = None
) -> str | None:
    """14 §3.6 第 11 条:扩展目录里的名单与 SHA-256 与锁文件逐个一致;返回失败类别或 None。"""
    expected = read_extension_lock(ext_dir / EXTENSION_LOCK_NAME)
    if expected is None:
        return "extensions_mismatch"
    found_dir = ext_dir / f"v{version or duckdb_version()}" / (plat or extension_platform())
    if not found_dir.is_dir():
        return "extensions_mismatch"
    present = {
        p.name.removesuffix(".duckdb_extension"): p for p in found_dir.glob("*.duckdb_extension")
    }
    if set(present) != set(expected):
        return "extensions_mismatch"
    for name, digest in expected.items():
        if _sha256(present[name]) != digest:
            return "extensions_mismatch"
    return None


def check_disk(settings: Settings, role: Role, data_root: Path, ext_dir: Path) -> None:
    problems: list[str] = []
    dirs = check_data_dirs(data_root, role)
    if dirs is not None:
        problems.append(f"DF_DATA_DIR: {dirs}")
    if role is not Role.TOOLS:
        ext = check_extensions(ext_dir)
        if ext is not None:
            problems.append(f"DF_DUCKDB_EXTENSION_DIR: {ext}")
    if problems:
        raise StartupFailed(EXIT_CONFIG, problems)


# ------------------------------------------------------------------ 串起来


@dataclass
class Booted:
    settings: Settings
    db: Database
    hook: ConnectionSelfCheck


async def boot(
    env: Mapping[str, str],
    role: Role,
    *,
    data_root: Path | None = None,
    ext_dir: Path = EXTENSION_DIR,
    on_fatal: Callable[[int], None] = exit_on_selfcheck_failure,
) -> Booted:
    """第 1–5 步;成功返回已开的连接池。`data_root` 缺省取 `DF_DATA_DIR`(固定 /data)。"""
    preflight_env(env)
    settings = load_or_fail(env, role)
    hook = ConnectionSelfCheck(on_fatal=on_fatal)
    db = await open_database(settings, role, hook)
    try:
        await migrate_or_wait(settings, role, db)
        await check_master_key(db, settings)
        check_disk(
            settings,
            role,
            Path(settings.data_dir) if data_root is None else data_root,
            ext_dir,
        )
    except BaseException:
        await db.close()
        raise
    hook.started = True
    for warning in settings.warnings:
        log.warning("startup.warning", extra={"warning": warning})
    return Booted(settings, db, hook)


# ------------------------------------------------------------------ 就绪探针(14 §8.1)


@dataclass
class Readiness:
    """`/readyz` 的各项。迁移核对要用 df_owner 连接(df_app 读不到版本表),结果缓存 60 秒。"""

    settings: Settings
    db: Database
    role: Role
    data_root: Path
    ext_dir: Path = EXTENSION_DIR
    migrations_ttl: float = 60.0
    _migrations: tuple[float, str] | None = field(default=None, init=False, repr=False)
    _local_work: asyncio.Task[dict[str, str]] | None = field(default=None, init=False, repr=False)

    async def _database(self) -> str:
        try:
            async with self.db.platform() as tx:
                await tx.fetchval("SELECT 1")
        except DatabaseUnavailable:
            return "db_unreachable"
        return "ok"

    async def _migrations_state(self) -> str:
        now = time.monotonic()
        if self._migrations is not None and now - self._migrations[0] < self.migrations_ttl:
            return self._migrations[1]
        try:
            state = (
                "pending" if await verify(self.settings.db_admin_url, runtime_db=self.db) else "ok"
            )
        except SelfCheckFailed:
            state = "db_identity_mismatch"
        except MigrationError as exc:
            state = f"migration_{exc.code}"
        except DatabaseUnavailable:
            state = "db_unreachable"
        self._migrations = (now, state)
        return state

    async def _master_key(self) -> str:
        try:
            await check_master_key(self.db, self.settings, create=False)
        except StartupFailed:
            return "master_key_mismatch"
        except DatabaseUnavailable:
            return "db_unreachable"
        return "ok"

    def _check_local(self) -> dict[str, str]:
        return {
            "data_dirs": check_data_dirs(self.data_root, self.role) or "ok",
            "extensions": check_extensions(self.ext_dir) or "ok",
        }

    async def _local_checks(self) -> dict[str, str]:
        # Local filesystem checks include actual writes and SHA-256 hashing.
        # Move them off the event loop and coalesce overlapping callers into
        # a single owned task; a timed-out/canceled HTTP request must not free
        # the slot while the worker thread is still running. Sequential checks
        # remain fresh, with no cached healthy result.
        task = self._local_work
        if task is None or task.done():
            task = asyncio.create_task(asyncio.to_thread(self._check_local))
            self._local_work = task

            def observe(done: asyncio.Task[dict[str, str]]) -> None:
                if not done.cancelled():
                    # Retrieve an exception even when every waiter disconnected.
                    # Awaiters still see the same exception, without raw logging here.
                    done.exception()

            task.add_done_callback(observe)
        return await asyncio.shield(task)

    async def checks(self) -> dict[str, str]:
        database = await self._database()
        if database != "ok":
            return {name: database for name in ("database", "migrations", "master_key")} | (
                await self._local_checks()
            )
        return {
            "database": database,
            "migrations": await self._migrations_state(),
            "master_key": await self._master_key(),
        } | await self._local_checks()

    async def paired(self) -> bool:
        try:
            async with self.db.platform() as tx:
                # A SaaS platform may be paired before any tenant is installed;
                # historical tenants can remain after reset/disable. Neither is
                # evidence of the current local pairing state.
                return bool(
                    await tx.fetchval(
                        "SELECT EXISTS(SELECT 1 FROM df.zens_link WHERE id=1 AND state='paired')"
                    )
                )
        except StoreError:
            return False

    async def warnings(self) -> list[str]:
        found = list(self.settings.warnings)
        if self.settings.tier >= 2 and not await self._worker_alive():
            found.append("worker_heartbeat_stale")
        return found

    async def _worker_alive(self) -> bool:
        try:
            async with self.db.platform() as tx:
                return bool(
                    await tx.fetchval(
                        """SELECT EXISTS (SELECT 1 FROM df.df_worker_heartbeats
                            WHERE role = 'worker'
                              AND beat_at > clock_timestamp() - make_interval(secs => $1))""",
                        float(WORKER_ALIVE_SECONDS),
                    )
                )
        except StoreError:
            return False
