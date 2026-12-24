"""Independent operations entrypoint (14 §2.8; phase-one bootstrap subset)."""

from __future__ import annotations

import argparse
import asyncio
import http.client
import json
import os
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

import datafoundation
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Settings
from datafoundation.entrypoints import HEARTBEAT_FILE
from datafoundation.startup import (
    ConnectionSelfCheck,
    StartupFailed,
    exit_on_selfcheck_failure,
    load_or_fail,
    open_database,
    preflight_env,
)
from datafoundation.store import migrate

DATA_ROOT = Path("/data")
DF_UID = 10001
DF_GID = 10001
HEARTBEAT_MAX_SECONDS = 90


@contextmanager
def _open_dir(parent: int, name: str, uid: int, gid: int) -> Iterator[int]:
    try:
        os.mkdir(name, mode=0o700, dir_fd=parent)
    except FileExistsError:
        pass
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        os.fchown(fd, uid, gid)
        os.fchmod(fd, 0o700)
        yield fd
    finally:
        os.close(fd)


def init_dirs(root: Path = DATA_ROOT, uid: int = DF_UID, gid: int = DF_GID) -> None:
    """Create the fixed dedicated volume subtree, never traverse symlinks."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchown(fd, uid, gid)
        os.fchmod(fd, 0o700)
        for name in ("lake", "files", "incoming"):
            with _open_dir(fd, name, uid, gid):
                pass
        with _open_dir(fd, "tmp", uid, gid) as tmp:
            with _open_dir(tmp, "worker", uid, gid):
                pass
    finally:
        os.close(fd)


def worker_healthy(path: Path = HEARTBEAT_FILE, *, now: float | None = None) -> bool:
    try:
        if not path.is_file() or path.is_symlink():
            return False
        age = (SYSTEM_CLOCK.now().timestamp() if now is None else now) - path.stat().st_mtime
        return 0 <= age <= HEARTBEAT_MAX_SECONDS
    except OSError:
        return False


def server_healthy() -> bool:
    connection = http.client.HTTPConnection("127.0.0.1", 8700, timeout=3)
    try:
        connection.request("GET", "/readyz")
        return connection.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def settings(role: Role) -> Settings:
    preflight_env(os.environ)
    return load_or_fail(os.environ, role)


async def _database_command(args: argparse.Namespace) -> int:
    cfg = settings(Role.TOOLS)
    hook = ConnectionSelfCheck(on_fatal=exit_on_selfcheck_failure)
    db = await open_database(cfg, Role.TOOLS, hook)
    try:
        if args.command == "migrate":
            if args.check:
                pending = await migrate.verify(cfg.db_admin_url, runtime_db=db)
                print(json.dumps({"pending": pending}, ensure_ascii=False))
                return 1 if pending else 0
            report = await migrate.migrate(
                cfg.db_admin_url, datafoundation.__version__, runtime_db=db
            )
            print(
                json.dumps(
                    {"applied": list(report.applied), "current": list(report.current)},
                    ensure_ascii=False,
                )
            )
            return 0
        pending = await migrate.verify(cfg.db_admin_url, runtime_db=db)
        async with db.platform() as tx:
            count = int(await tx.fetchval("SELECT count(*) FROM df.list_tenants()"))
            state = await tx.fetchval("SELECT state FROM df.zens_link WHERE id=1")
        print(
            json.dumps(
                {
                    "version": datafoundation.__version__,
                    "tier": cfg.tier,
                    "mode": cfg.deploy_mode,
                    "paired": state == "paired",
                    "tenant_count": count,
                    "migration_pending": pending,
                },
                ensure_ascii=False,
            )
        )
        return 1 if pending else 0
    finally:
        await db.close()


def admin_main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="df-admin")
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("init-dirs")
    cfg_parser = sub.add_parser("check-config")
    cfg_parser.add_argument("--role", choices=("server", "worker", "tools"), default="tools")
    migration = sub.add_parser("migrate")
    migration.add_argument("--check", action="store_true")
    health = sub.add_parser("health")
    who = health.add_mutually_exclusive_group(required=True)
    who.add_argument("--server", action="store_true")
    who.add_argument("--worker", action="store_true")
    status = sub.add_parser("status")
    status.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        if args.command == "init-dirs":
            init_dirs()
            return 0
        if args.command == "health":
            return 0 if (server_healthy() if args.server else worker_healthy()) else 1
        if args.command == "check-config":
            settings(Role[args.role.upper()])
            print("config ok")
            return 0
        return asyncio.run(_database_command(args))
    except StartupFailed as exc:
        for line in exc.lines:
            print(line, file=sys.stderr)
        return exc.exit_code
    except Exception as exc:
        print(f"{args.command}: {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(admin_main())
