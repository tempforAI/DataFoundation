"""Phase-one local metadata and file snapshot backup; no production rollout claim."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import shutil
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from importlib.metadata import version
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import asyncpg

import datafoundation
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Secret, Settings
from datafoundation.store import Database, Tx, migrate
from datafoundation.store.backup_codec import (
    FILES,
    BackupError,
    EncryptWriter,
    decrypt,
    extract_tar,
    manifest_sig,
    master_id,
    safe_tar,
)
from datafoundation.store.selfcheck import check_admin_connection

LOCK_NAME = "df_backup"
RESTORE_MARKER = ".df-restore-in-progress"


def _key(settings: Settings) -> Secret:
    key = settings.backup_key
    if not isinstance(key, Secret) or key == settings.master_key:
        raise BackupError("backup_key_missing_or_not_independent")
    return key


def _require_local_tier1(settings: Settings) -> None:
    if settings.tier != 1 or settings.lake_storage != "local":
        raise BackupError("backup_only_local_tier1")


def pg_env(dsn: Secret) -> dict[str, str]:
    """Credentials stay in process environment, never in argv or logs."""
    p = urlsplit(dsn.reveal())
    query = parse_qs(p.query, keep_blank_values=True)
    supported = {"sslmode", "sslrootcert", "sslcert", "sslkey"}
    if set(query) - supported or any(len(v) != 1 for v in query.values()):
        raise BackupError("backup_dsn_options_unsupported")
    if not p.hostname or not p.username or not p.path.strip("/"):
        raise BackupError("backup_dsn_invalid")
    database = unquote(p.path[1:])
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,62}", database):
        raise BackupError("backup_database_name_unsupported")
    result = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": "C",
        "PGHOST": p.hostname,
        "PGPORT": str(p.port or 5432),
        "PGUSER": unquote(p.username),
        "PGDATABASE": database,
        "PGPASSWORD": unquote(p.password or ""),
        "PGCONNECT_TIMEOUT": "10",
    }
    for k, v in query.items():
        result["PG" + k.upper()] = v[0]
    return result


@asynccontextmanager
async def _locked(settings: Settings, db: Database) -> AsyncIterator[Any]:
    conn = await asyncpg.connect(settings.db_admin_url.reveal(), timeout=10)
    try:
        async with conn.transaction():
            await check_admin_connection(Tx(conn), db)
        try:
            await asyncio.wait_for(
                conn.execute(
                    "SELECT pg_advisory_lock(pg_catalog.hashtextextended($1, 0))", LOCK_NAME
                ),
                600,
            )
        except TimeoutError:
            raise BackupError("backup_in_progress") from None
        yield conn
    finally:
        await conn.close()  # session advisory lock automatically released


async def _wait(proc: asyncio.subprocess.Process, limit: float = 3600) -> None:
    try:
        if await asyncio.wait_for(proc.wait(), limit):
            raise BackupError("backup_postgres_tool_failed")
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


def _open_private(path: Path) -> Any:
    return os.fdopen(
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb"
    )


async def _dump(settings: Settings, snapshot: str, target: Path, key: Secret) -> dict[str, Any]:
    proc = await asyncio.create_subprocess_exec(
        "pg_dump",
        "-Fc",
        "--snapshot",
        snapshot,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=pg_env(settings.db_admin_url),
    )
    try:
        if proc.stdout is None:
            raise BackupError("backup_postgres_tool_failed")
        with _open_private(target) as raw:
            writer = EncryptWriter(raw, target.name, key)
            async with asyncio.timeout(3600):
                while chunk := await proc.stdout.read(4 * 1024 * 1024):
                    writer.write(chunk)
                await _wait(proc)
            return asdict(writer.finish())
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


def _archive(source: Path, target: Path, key: Secret) -> dict[str, Any]:
    with _open_private(target) as raw:
        writer = EncryptWriter(raw, target.name, key)
        count = safe_tar(source, writer)
        return asdict(writer.finish()) | {"file_count": count}


def _write_private(path: Path, data: bytes) -> None:
    with _open_private(path) as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _read_manifest(folder: Path, settings: Settings) -> dict[str, Any]:
    if not folder.is_dir() or folder.is_symlink():
        raise BackupError("backup_directory_invalid")
    manifest_path, signature_path = folder / "manifest.json", folder / "manifest.sig"
    if any(x.is_symlink() or not x.is_file() for x in (manifest_path, signature_path)):
        raise BackupError("backup_manifest_invalid")
    raw = manifest_path.read_bytes()
    signature = signature_path.read_text(encoding="ascii").strip()
    if not hmac.compare_digest(signature, manifest_sig(_key(settings), raw)):
        raise BackupError("backup_manifest_signature_invalid")
    try:
        data: dict[str, Any] = json.loads(raw)
    except (ValueError, TypeError):
        raise BackupError("backup_manifest_invalid") from None
    if data.get("format") != "df/backup/v1" or set(data.get("files", {})) != set(FILES):
        raise BackupError("backup_manifest_invalid")
    if not hmac.compare_digest(str(data.get("master_id", "")), master_id(settings.master_key)):
        raise BackupError("backup_master_key_mismatch")
    known = [m.version for m in migrate.load_migrations()]
    backed = data.get("migrations")
    if not isinstance(backed, list) or backed != known[: len(backed)]:
        raise BackupError("backup_migration_incompatible")
    if data.get("tier") != 1 or data.get("storage") != "local":
        raise BackupError("backup_scope_incompatible")
    return data


def verify(folder: Path, settings: Settings, plaintext: Path | None = None) -> dict[str, Any]:
    """Authenticate all files and the signed manifest before any restore mutation."""
    data = _read_manifest(folder, settings)
    key = _key(settings)
    for name in FILES:
        source = folder / name
        if not source.is_file() or source.is_symlink():
            raise BackupError("backup_file_missing")
        with source.open("rb") as encrypted:
            if plaintext is None:
                digest = decrypt(encrypted, name, key)
            else:
                with _open_private(plaintext / name.removesuffix(".enc")) as target:
                    digest = decrypt(encrypted, name, key, target)
        for k, v in asdict(digest).items():
            if data["files"][name].get(k) != v:
                raise BackupError("backup_file_digest_mismatch")
    return data


async def run_backup(
    settings: Settings, db: Database, data_root: Path, backup_root: Path, *, purpose: str = "manual"
) -> Path:
    if purpose not in ("daily", "manual", "pre-upgrade", "pre-migration"):
        raise BackupError("backup_purpose_invalid")
    _require_local_tier1(settings)
    key = _key(settings)
    if not backup_root.is_dir() or backup_root.is_symlink():
        raise BackupError("backup_root_invalid")
    previous = [
        sum(p.stat().st_size for p in folder.iterdir() if p.is_file())
        for folder in backup_root.glob("df-*")
        if folder.is_dir() and not folder.is_symlink()
    ]
    if previous and shutil.disk_usage(backup_root).free < max(previous) * 1.5:
        raise BackupError("backup_disk_space_insufficient")
    tmp = Path(tempfile.mkdtemp(prefix=".df-backup-", dir=backup_root))
    try:
        async with _locked(settings, db) as conn:
            # Export the exact PostgreSQL repeatable-read snapshot used by pg_dump.
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                row = await conn.fetchrow(
                    "SELECT pg_export_snapshot() AS snapshot, transaction_timestamp() AS t"
                )
                db_version = await conn.fetchval("SHOW server_version")
                vector_version = await conn.fetchval(
                    "SELECT extversion FROM pg_extension WHERE extname='vector'"
                )
                migrations = await conn.fetch(
                    "SELECT version FROM df.df_schema_migrations ORDER BY version"
                )
                tenants = await conn.fetch("SELECT id FROM df.list_tenants() ORDER BY id")
                dump = await _dump(settings, row["snapshot"], tmp / FILES[0], key)
            metadata = {
                "format": "df/backup/v1",
                "snapshot_at": row["t"].isoformat(),
                "purpose": purpose,
                "app_version": datafoundation.__version__,
                "duckdb_version": version("duckdb"),
                "postgres_version": db_version,
                "vector_version": vector_version,
                "ducklake_version": "08089b16dc",
                "migrations": [r["version"] for r in migrations],
                "master_id": master_id(settings.master_key),
                "tenant_ids": [str(r["id"]) for r in tenants],
                "tier": 1,
                "storage": "local",
                "files": {
                    FILES[0]: dump,
                    FILES[1]: _archive(data_root / "lake", tmp / FILES[1], key),
                    FILES[2]: _archive(data_root / "files", tmp / FILES[2], key),
                },
            }
            manifest = (
                json.dumps(metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                + "\n"
            ).encode()
            _write_private(tmp / "manifest.json", manifest)
            _write_private(
                tmp / "manifest.sig", (manifest_sig(key, manifest) + "\n").encode("ascii")
            )
            verify(tmp, settings)
        dest = backup_root / ("df-" + SYSTEM_CLOCK.now().strftime("%Y%m%d-%H%M%S-%f"))
        if dest.exists():
            raise BackupError("backup_name_collision")
        tmp.rename(dest)
        return dest
    finally:
        if tmp.exists():
            shutil.rmtree(tmp)


async def _restore_list(dump: Path, target: Path, conn: Any, data: dict[str, Any]) -> None:
    """Do not drop DBA-owned pgvector in an externally provisioned database."""
    if data.get("vector_version") != await conn.fetchval(
        "SELECT extversion FROM pg_extension WHERE extname='vector'"
    ):
        raise BackupError("restore_vector_version_mismatch")
    proc = await asyncio.create_subprocess_exec(
        "pg_restore",
        "--list",
        str(dump),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    raw, _ = await proc.communicate()
    if proc.returncode:
        raise BackupError("backup_postgres_tool_failed")
    lines = []
    for line in raw.decode("utf-8").splitlines():
        # Only the exact extension definition/comment are excluded; preserve all
        # application tables, ACLs and data. Target DBA already installed vector.
        if " EXTENSION - " in line and not line.startswith(";"):
            if " EXTENSION - vector " not in line:
                raise BackupError("restore_unexpected_extension")
            continue
        if " COMMENT - EXTENSION vector " in line and not line.startswith(";"):
            continue
        lines.append(line)
    _write_private(target, ("\n".join(lines) + "\n").encode("utf-8"))


async def restore(
    settings: Settings, db: Database, backup: Path, data_root: Path, *, offline: bool
) -> None:
    """Restore only while services are stopped; marker keeps crash-recovery fail-closed."""
    _require_local_tier1(settings)
    if not offline:
        raise BackupError("restore_requires_offline_confirmation")
    marker = data_root / "incoming" / RESTORE_MARKER
    staged = Path(tempfile.mkdtemp(prefix=".df-restore-", dir=data_root))
    old: list[tuple[Path, Path]] = []
    swapped: list[Path] = []
    marker_created = False
    restore_committed = False
    restore_started = False
    keep_staged = False
    try:
        metadata = verify(backup, settings, staged)
        extract_tar(staged / "lake.tar", staged, "lake")
        extract_tar(staged / "files.tar", staged, "files")
        async with _locked(settings, db) as conn:
            await _restore_list(staged / "meta.dump", staged / "restore.list", conn, metadata)
            if await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_namespace "
                "WHERE nspname NOT IN ('df','public','information_schema') "
                "AND nspname NOT LIKE 'pg_%')"
            ):
                raise BackupError("restore_non_df_schema_present")
            if await conn.fetchval(
                """SELECT EXISTS (SELECT 1 FROM pg_class c
                   JOIN pg_namespace n ON n.oid=c.relnamespace
                   WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','f','S')
                   AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid='pg_class'::regclass
                    AND d.objid=c.oid AND d.deptype='e'))"""
            ):
                raise BackupError("restore_non_df_public_relations_present")
            _write_private(marker, b"restore-in-progress\n")
            marker_created = True
            for name in ("lake", "files"):
                live = data_root / name
                if not live.is_dir() or live.is_symlink():
                    raise BackupError("restore_data_dir_invalid")
                before = staged / ("old-" + name)
                live.rename(before)
                old.append((live, before))
                (staged / name).rename(live)
                swapped.append(live)
            # pg_restore --clean drops partition child indexes before their
            # parent on this schema (PG16.2 reproduced failure). Generate its
            # authenticated archive SQL and replace only the dedicated DF schema
            # within one psql transaction instead.
            sql_path = staged / "restore.sql"
            _write_private(sql_path, b"")
            proc = await asyncio.create_subprocess_exec(
                "pg_restore",
                "--use-list",
                str(staged / "restore.list"),
                "--file",
                str(sql_path),
                str(staged / "meta.dump"),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await _wait(proc)
            drop_sql = staged / "drop.sql"
            _write_private(drop_sql, b"DROP SCHEMA IF EXISTS df CASCADE;\n")
            restore_started = True
            proc = await asyncio.create_subprocess_exec(
                "psql",
                "--no-psqlrc",
                "--single-transaction",
                "--set",
                "ON_ERROR_STOP=1",
                "--dbname",
                pg_env(settings.db_admin_url)["PGDATABASE"],
                "--file",
                str(drop_sql),
                "--file",
                str(sql_path),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                env=pg_env(settings.db_admin_url),
            )
            await _wait(proc)
            restore_committed = True
    except BaseException:
        if restore_started and not restore_committed:
            # The outcome after connection/process failure can be ambiguous. Keep the
            # service marker and both generations rather than guessing the DB state.
            keep_staged = True
        elif not restore_committed:
            try:
                for live in reversed(swapped):
                    live.rename(staged / ("failed-" + live.name))
                for live, before in reversed(old):
                    before.rename(live)
            except OSError:
                keep_staged = True
        raise
    finally:
        # On any rollback failure retain both the marker and staged data for operator recovery.
        if marker_created and not keep_staged:
            marker.unlink(missing_ok=True)
        if not keep_staged:
            shutil.rmtree(staged)
        else:
            # Keep the two file generations and marker, not decrypted archive artifacts.
            for name in (
                "meta.dump",
                "lake.tar",
                "files.tar",
                "restore.sql",
                "drop.sql",
                "restore.list",
            ):
                (staged / name).unlink(missing_ok=True)
