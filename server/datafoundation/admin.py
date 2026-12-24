"""Independent operations entrypoint (14 §2.8; phase-one bootstrap subset)."""

from __future__ import annotations

import argparse
import asyncio
import http.client
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
from uuid import uuid4

import datafoundation
from datafoundation.audit.anchor import verify_tenant
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Settings
from datafoundation.entrypoints import HEARTBEAT_FILE
from datafoundation.startup import (
    EXTENSION_DIR,
    ConnectionSelfCheck,
    Readiness,
    StartupFailed,
    exit_on_selfcheck_failure,
    load_or_fail,
    open_database,
    preflight_env,
)
from datafoundation.store import backup, backup_retention, migrate
from datafoundation.store.backup_codec import BackupError
from datafoundation.store.db import Database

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
    """Create the fixed subtree, never traverse symlinks or chmod unrelated files."""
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
    # HTTPConnection does not follow redirects or read proxy configuration.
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


BACKUP_ROOT = Path("/backups")


def _backup_folder(name: str) -> Path:
    root = BACKUP_ROOT.resolve(strict=True)
    path = root / name
    if path.is_symlink() or path.resolve(strict=True).parent != root:
        raise BackupError("backup_path_invalid")
    return path


def _selftest_engine() -> int:
    # Use the engine owner's factory only; no direct duckdb.connect outside this package.
    factory = import_module("datafoundation.engine.factory")
    with tempfile.TemporaryDirectory(prefix="df-engine-selftest-") as dirname:
        root = Path(dirname).resolve()
        tenant = uuid4()
        (root / "files" / str(tenant)).mkdir(parents=True)
        spec = factory.SnapshotSpec(
            root, EXTENSION_DIR, tenant, preload=("postgres", "ducklake", "excel", "httpfs")
        )
        connection = factory.open_locked_snapshot(spec)
        try:
            if connection.execute("SELECT 1").fetchone() != (1,):
                return 1
        finally:
            connection.close()
    print("engine selftest ok")
    return 0


async def _pair_command(args: argparse.Namespace, cfg: Settings, db: Database) -> int:
    if args.action == "status":
        async with db.platform() as tx:
            state = await tx.fetchval("SELECT state FROM df.zens_link WHERE id=1")
        print(json.dumps({"state": state or "unpaired"}))
        return 0
    if args.action in ("reset", "rotate-secret") and not args.yes:
        print("pairing: explicit --yes required", file=sys.stderr)
        return 1
    if args.action == "reset":
        service = import_module("datafoundation.bridge.pairing_admin")
        result = await service.reset_pairing(db, cfg)
        print(
            json.dumps({"changed": result.changed, "tenants_suspended": result.tenants_suspended})
        )
        return 0
    if args.action == "rotate-secret":
        service = import_module("datafoundation.bridge.pairing_admin")
        expiry = await service.rotate_pairing_secret(db, cfg)
        print(json.dumps({"old_secret_expires_at": expiry.isoformat(), "reload_required": True}))
        return 0
    if not server_healthy():
        print("pairing: local_server_not_ready", file=sys.stderr)
        return 1
    pairing = import_module("datafoundation.bridge.pairing")
    runtime = import_module("datafoundation.bridge.runtime")
    if args.action == "retry":
        client = runtime.make_client(cfg)
        try:
            paired = await pairing.pair_once(db, cfg, client)
        finally:
            await client.aclose()
        print(json.dumps({"paired": bool(paired)}))
        return 0 if paired else 1
    if args.action == "update-manifest":
        bootstrap = import_module("datafoundation.bridge.paired_sso")
        paired = await bootstrap.load_paired_sso(db, cfg)
        if paired is None:
            return 1
        try:
            changed = await pairing.sync_manifest(db, cfg, paired.client, paired.credentials)
        finally:
            await paired.aclose()
        print(json.dumps({"updated": bool(changed)}))
        return 0
    # Do not duplicate protocol logic or claim success on an incomplete pairing lifecycle.
    print("pairing: operation_not_available", file=sys.stderr)
    return 1


async def _database_command(args: argparse.Namespace) -> int:
    role = Role.SERVER if args.command == "pairing" and args.action != "status" else Role.TOOLS
    cfg = settings(role)
    hook = ConnectionSelfCheck(on_fatal=exit_on_selfcheck_failure)
    db = await open_database(cfg, role, hook)
    try:
        if args.command == "pairing":
            return await _pair_command(args, cfg, db)
        if args.command == "backup":
            dest = await backup.run_backup(cfg, db, DATA_ROOT, BACKUP_ROOT, purpose=args.purpose)
            print(json.dumps({"backup": dest.name, "verified": True}))
            return 0
        if args.command == "audit":
            async with db.platform() as tx:
                tenants = await tx.fetch("SELECT id FROM df.list_tenants()")
            totals = {"ok": 0, "mismatch": 0, "verify_error": 0}
            for tenant in tenants:
                for kind, days in (
                    ("operation", 400),
                    ("access", int(cfg.access_log_retention_days)),
                ):
                    result = await verify_tenant(
                        db, tenant["id"], SYSTEM_CLOCK, log_kind=kind, retention_days=days
                    )
                    status = (
                        result.status if result.status in ("ok", "mismatch") else "verify_error"
                    )
                    totals[status] += 1
            print(json.dumps({"tenant_count": len(tenants), "checks": totals}))
            return 1 if totals["mismatch"] or totals["verify_error"] else 0
        if args.command == "restore":
            if not args.yes or not args.offline_confirmed:
                print("restore: requires explicit --yes and --offline-confirmed", file=sys.stderr)
                return 1
            await backup.restore(cfg, db, _backup_folder(args.source), DATA_ROOT, offline=True)
            print("restore ok")
            return 0
        if args.command == "doctor":
            probe = Readiness(cfg, db, role, DATA_ROOT)
            checks = await probe.checks()
            print(
                json.dumps(
                    {
                        "checks": checks,
                        "paired": await probe.paired(),
                        "warnings": await probe.warnings(),
                    },
                    ensure_ascii=False,
                )
            )
            return 0 if all(x == "ok" for x in checks.values()) else 1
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
            tenants = await tx.fetch("SELECT id FROM df.list_tenants()")
            state = await tx.fetchval("SELECT state FROM df.zens_link WHERE id=1")
            workers = await tx.fetchval(
                """SELECT count(*) FROM df.df_worker_heartbeats
                   WHERE beat_at > clock_timestamp() - interval '90 seconds'"""
            )
        jobs = {"pending": 0, "running": 0}
        org_missing = 0
        org_stale = 0
        audit = {"ok": 0, "mismatch": 0, "verify_error": 0, "missing": 0}
        for tenant in tenants:
            async with db.in_tenant(tenant["id"]) as tx:
                for row in await tx.fetch(
                    "SELECT status,count(*) AS n FROM df.df_jobs "
                    "WHERE status IN ('pending','running') GROUP BY status"
                ):
                    jobs[row["status"]] += int(row["n"])
                age = await tx.fetchval(
                    "SELECT extract(epoch FROM clock_timestamp()-synced_at) FROM df.org_snapshots"
                )
                if age is None:
                    org_missing += 1
                elif float(age) > 600:
                    org_stale += 1
                last = await tx.fetchval(
                    "SELECT status FROM df.audit_integrity_checks ORDER BY checked_at DESC LIMIT 1"
                )
                audit[
                    "verify_error" if last == "error" else str(last) if last in audit else "missing"
                ] += 1
        disk = shutil.disk_usage(DATA_ROOT) if DATA_ROOT.is_dir() else None
        print(
            json.dumps(
                {
                    "version": datafoundation.__version__,
                    "tier": cfg.tier,
                    "mode": cfg.deploy_mode,
                    "paired": state == "paired",
                    "pairing_state": state or "unpaired",
                    "tenant_count": len(tenants),
                    "migration_pending": pending,
                    "active_workers": int(workers),
                    "job_backlog": jobs,
                    "org_missing": org_missing,
                    "org_stale_over_600s": org_stale,
                    "audit_latest_counts": audit,
                    "disk_free_bytes": disk.free if disk else None,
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
    cfg = sub.add_parser("check-config")
    cfg.add_argument("--role", choices=("server", "worker", "tools"), default="tools")
    migration = sub.add_parser("migrate")
    migration.add_argument("--check", action="store_true")
    health = sub.add_parser("health")
    who = health.add_mutually_exclusive_group(required=True)
    who.add_argument("--server", action="store_true")
    who.add_argument("--worker", action="store_true")
    status = sub.add_parser("status")
    status.add_argument("--json", action="store_true")
    sub.add_parser("doctor")
    selftest = sub.add_parser("selftest")
    selftest.add_argument("component", choices=("engine",))
    pair = sub.add_parser("pairing")
    pair.add_argument(
        "action", choices=("status", "retry", "reset", "rotate-secret", "update-manifest")
    )
    pair.add_argument("--yes", action="store_true")
    back = sub.add_parser("backup")
    back.add_argument("action", choices=("run", "verify", "list", "prune"))
    back.add_argument("name", nargs="?")
    back.add_argument(
        "--purpose", choices=("daily", "manual", "pre-upgrade", "pre-migration"), default="manual"
    )
    back.add_argument("--keep-daily", type=int, default=7)
    back.add_argument("--keep-weekly", type=int, default=4)
    back.add_argument("--keep-monthly", type=int, default=6)
    back.add_argument("--timezone", default="UTC")
    back.add_argument("--yes", action="store_true")
    audit = sub.add_parser("audit")
    audit.add_argument("action", choices=("verify",))
    restore = sub.add_parser("restore")
    restore.add_argument("--from", dest="source", required=True)
    restore.add_argument("--yes", action="store_true")
    restore.add_argument("--offline-confirmed", action="store_true")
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
        if args.command == "selftest":
            return _selftest_engine()
        if args.command == "backup" and args.action != "run":
            backup_cfg = settings(Role.TOOLS)
            if args.action == "verify":
                if not args.name:
                    return 1
                backup.verify(_backup_folder(args.name), backup_cfg)
                print("backup verified")
            elif args.action == "prune":
                names = backup_retention.prune(
                    BACKUP_ROOT,
                    backup_cfg,
                    daily=args.keep_daily,
                    weekly=args.keep_weekly,
                    monthly=args.keep_monthly,
                    timezone=args.timezone,
                    confirmed=args.yes,
                )
                print(json.dumps({"dry_run": not args.yes, "generations": names}))
            else:
                print(
                    json.dumps(
                        sorted(
                            p.name
                            for p in BACKUP_ROOT.glob("df-*")
                            if p.is_dir() and not p.is_symlink()
                        )
                    )
                )
            return 0
        return asyncio.run(_database_command(args))
    except StartupFailed as exc:
        for line in exc.lines:
            print(line, file=sys.stderr)
        return exc.exit_code
    except BackupError as exc:
        print(f"{args.command}: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        # Only categories: database/OS exceptions may include path, DSN or secrets.
        print(f"{args.command}: {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(admin_main())
