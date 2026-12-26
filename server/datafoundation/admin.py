"""Independent operations entrypoint (14 §2.8; phase-one bootstrap subset)."""

from __future__ import annotations

import argparse
import asyncio
import http.client
import json
import os
import sys
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
from uuid import UUID, uuid4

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
from datafoundation.tenancy import admin_ops, egress_admin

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
            link = await tx.fetchrow("SELECT state,protocol_version FROM df.zens_link WHERE id=1")
            tenants = await tx.fetch("SELECT id,status FROM df.list_tenants()")
        synced = 0
        for tenant in tenants:
            async with db.in_tenant(tenant["id"]) as tx:
                synced += int(
                    bool(await tx.fetchval("SELECT EXISTS(SELECT 1 FROM df.org_snapshots)"))
                )
        print(
            json.dumps(
                {
                    "state": link["state"] if link else "unpaired",
                    "protocol_version": link["protocol_version"] if link else None,
                    "tenant_count": len(tenants),
                    "active_tenants": sum(row["status"] == "active" for row in tenants),
                    "org_snapshot_count": synced,
                }
            )
        )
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
    role = (
        Role.SERVER
        if args.command in ("egress", "zens")
        or (args.command == "pairing" and args.action != "status")
        else Role.TOOLS
    )
    cfg = settings(role)
    hook = ConnectionSelfCheck(on_fatal=exit_on_selfcheck_failure)
    db = await open_database(cfg, role, hook)
    try:
        if args.command == "pairing":
            return await _pair_command(args, cfg, db)
        if args.command == "selftest":
            pending = await migrate.verify(cfg.db_admin_url, runtime_db=db)
            if pending:
                print(json.dumps({"database": "migrations_pending", "pending": pending}))
                return 1
            await migrate.run_selfcheck(cfg.db_admin_url, runtime_db=db)
            print(json.dumps({"database": "ok"}))
            return 0
        if args.command == "keys":
            if args.action == "inventory":
                # Explicit read-only legacy preflight; never a rotation or key-removal proof.
                from datafoundation.store.key_epoch_inventory import observe_legacy_key_inventory

                inventory_report = await observe_legacy_key_inventory(
                    db, cfg.master_key, cfg.master_key_previous
                )
                print(json.dumps(inventory_report, sort_keys=True))
                return 0 if inventory_report.get("observed_single_legacy_key") is True else 1
            print(json.dumps(await admin_ops.key_counts(db), sort_keys=True))
            return 0
        if args.command == "zens":
            diagnostics = import_module("datafoundation.bridge.diagnostics")
            report = await diagnostics.check_zens(db, cfg)
            print(json.dumps(report, ensure_ascii=False, sort_keys=True))
            return 0 if report.get("status") == "ok" else 1
        if args.command == "egress":
            if args.action == "list":
                print(json.dumps(await egress_admin.list_rules(db, cfg, args.tenant), default=str))
                return 0
            actor = admin_ops.operator_actor(args.operator, args.yes)
            if args.action == "remove":
                await egress_admin.remove_rule(db, cfg, args.tenant, actor, args.rule)
                print(json.dumps({"removed": str(args.rule)}))
            else:
                candidate = egress_admin.candidate(
                    cfg,
                    SYSTEM_CLOCK,
                    kind=args.action,
                    target=args.target,
                    note=args.note,
                    expires=args.expires,
                )
                rule = await egress_admin.add_rule(db, cfg, args.tenant, actor, candidate)
                print(json.dumps({"rule_id": str(rule)}))
            return 0
        if args.command == "tenant":
            if args.action == "list":
                print(json.dumps(await admin_ops.list_tenants(db), ensure_ascii=False))
                return 0
            tenant = args.tenant
            if args.action == "show":
                print(json.dumps(await admin_ops.show_tenant(db, tenant), default=str))
                return 0
            actor = admin_ops.operator_actor(args.operator, args.yes)
            if args.action == "suspend":
                ended = await admin_ops.suspend(db, tenant, actor, SYSTEM_CLOCK)
                print(json.dumps({"tenant": str(tenant), "sessions_ended": ended}))
            elif args.action == "resume":
                await admin_ops.resume(db, tenant, actor)
                print(json.dumps({"tenant": str(tenant), "resumed": True}))
            else:
                quota = admin_ops.file_quota(args.file_bytes, cfg.deploy_mode)
                changed = await admin_ops.set_file_quota(db, tenant, quota, actor)
                print(
                    json.dumps(
                        {"tenant": str(tenant), "changed": changed, "file_quota_bytes": quota}
                    )
                )
            return 0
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
        from datafoundation.operational_metrics import snapshot

        pending = await migrate.verify(cfg.db_admin_url, runtime_db=db)
        async with asyncio.timeout(15):
            report = await snapshot(db, cfg, DATA_ROOT)
        report["migration_pending"] = pending
        print(json.dumps(report, ensure_ascii=False))
        return 1 if pending else 0
    finally:
        await db.close()


def _tenant_identifier(value: str) -> UUID:
    try:
        result = UUID(value)
        if str(result) != value or result.int == 0:
            raise ValueError
        return result
    except ValueError:
        raise argparse.ArgumentTypeError("invalid tenant identifier") from None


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
    selftest.add_argument("component", choices=("engine", "db"))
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
    keys = sub.add_parser("keys")
    keys.add_argument("action", choices=("status", "inventory"))
    zens = sub.add_parser("zens")
    zens.add_argument("action", choices=("check",))
    egress = sub.add_parser("egress")
    egress_cmd = egress.add_subparsers(dest="action", required=True)
    egress_list = egress_cmd.add_parser("list")
    egress_list.add_argument("--tenant", type=_tenant_identifier, required=True)
    for action in ("allow", "restrict", "remove"):
        cmd = egress_cmd.add_parser(action)
        cmd.add_argument("--tenant", type=_tenant_identifier, required=True)
        cmd.add_argument("--operator", required=True)
        cmd.add_argument("--yes", action="store_true")
        if action == "remove":
            cmd.add_argument("--rule", type=_tenant_identifier, required=True)
        else:
            cmd.add_argument("--target", required=True)
            cmd.add_argument("--note")
            cmd.add_argument("--expires")
    tenant = sub.add_parser("tenant")
    tenant_cmd = tenant.add_subparsers(dest="action", required=True)
    tenant_cmd.add_parser("list")
    show = tenant_cmd.add_parser("show")
    show.add_argument("--tenant", type=_tenant_identifier, required=True)
    for action in ("suspend", "resume", "set-quota"):
        cmd = tenant_cmd.add_parser(action)
        cmd.add_argument("--tenant", type=_tenant_identifier, required=True)
        cmd.add_argument("--operator", required=True)
        cmd.add_argument("--yes", action="store_true")
        if action == "set-quota":
            cmd.add_argument("--file-bytes", required=True)
    restore = sub.add_parser("restore")
    restore.add_argument("--from", dest="source", required=True)
    restore.add_argument("--yes", action="store_true")
    restore.add_argument("--offline-confirmed", action="store_true")
    args = ap.parse_args(argv)
    try:
        if args.command in ("tenant", "egress") and args.action not in ("list", "show"):
            admin_ops.operator_actor(args.operator, args.yes)
        if args.command == "init-dirs":
            init_dirs()
            return 0
        if args.command == "health":
            return 0 if (server_healthy() if args.server else worker_healthy()) else 1
        if args.command == "check-config":
            settings(Role[args.role.upper()])
            print("config ok")
            return 0
        if args.command == "selftest" and args.component == "engine":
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
    except admin_ops.OperatorError as exc:
        print(f"{args.command}: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        # Only categories: database/OS exceptions may include path, DSN or secrets.
        print(f"{args.command}: {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(admin_main())
