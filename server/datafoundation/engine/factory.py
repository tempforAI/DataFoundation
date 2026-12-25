"""Phase-one file-snapshot instance factory (08 §2.1–2.2, §2.5).

Internal only: the locked connection is not a user-SQL authorization boundary.
The gateway and OS-level read-only mount remain mandatory. Source/lake attachment
and production instance management are not registered here. The reserved
one-use local lake hook is synthetic-only and does not enable runtime mounting.
"""

from __future__ import annotations

import hashlib
import logging
import platform
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import UUID

import duckdb

if TYPE_CHECKING:
    from datafoundation.connect.postgres_attach import PreparedPostgres
    from datafoundation.engine.lake_mount import _NativeLake

Role = Literal["server", "worker"]
_BUILTIN_EXTENSIONS = frozenset({"core_functions", "icu", "json", "parquet"})
_APPROVED_EXTENSIONS = {
    "postgres": "postgres_scanner",
    "mysql": "mysql_scanner",
    "ducklake": "ducklake",
    "excel": "excel",
    "httpfs": "httpfs",
}


class EngineUnavailable(RuntimeError):
    """Do not expose native exceptions, configuration, or paths to callers."""


class EngineCleanupFailed(EngineUnavailable):
    """Native cleanup failed; capacity owner must quarantine the reservation."""


@dataclass(frozen=True)
class SnapshotSpec:
    """Trusted deployment inputs, not user-controlled paths or SQL."""

    data_dir: Path
    extension_dir: Path
    tenant_id: UUID
    role: Role = "server"
    job_id: UUID | None = None
    memory_mib: int = 512
    threads: int = 2
    temp_quota_mib: int = 2048
    preload: tuple[str, ...] = ()


def _directory(path: Path) -> Path:
    if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir():
        raise EngineUnavailable("engine directory invalid")
    return path


def _paths(spec: SnapshotSpec) -> tuple[list[str], str]:
    root = _directory(spec.data_dir)
    if not isinstance(spec.tenant_id, UUID):
        raise EngineUnavailable("engine tenant invalid")
    tenant = str(spec.tenant_id)
    files = _directory(root / "files" / tenant)
    if spec.role == "server":
        if spec.job_id is not None or spec.memory_mib != 512 or spec.threads != 2:
            raise EngineUnavailable("server role configuration invalid")
        return [f"{files}/"], ""
    if spec.role != "worker" or not isinstance(spec.job_id, UUID):
        raise EngineUnavailable("worker role configuration invalid")
    if not 256 <= spec.memory_mib <= 8192 or spec.temp_quota_mib < 1:
        raise EngineUnavailable("worker resource configuration invalid")
    spill = _directory(root / "tmp" / "worker" / tenant / str(spec.job_id))
    return [f"{files}/", f"{spill}/"], str(spill)


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _display_mib(value: int) -> str:
    if value == 0:
        return "0 bytes"
    if value < 1024:
        return f"{value:.1f} MiB"
    if value < 1024 * 1024:
        return f"{value / 1024:.1f} GiB"
    return f"{value / (1024 * 1024):.1f} TiB"


def _verified_preloads(
    extension_dir: Path, requested: tuple[str, ...]
) -> dict[str, tuple[Path, str]]:
    if not requested:
        return {}
    if sys.platform != "linux":
        raise EngineUnavailable("unsupported extension platform")
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine().lower())
    if arch is None or duckdb.__version__ != "2.0.1":
        raise EngineUnavailable("unsupported extension ABI")
    lock = extension_dir / "duckdb-extensions.lock"
    if lock.is_symlink() or not lock.is_file():
        raise EngineUnavailable("engine extension lock missing")
    entries: dict[str, tuple[str, str]] = {}
    for line in lock.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split()
        if len(parts) != 4:
            raise EngineUnavailable("engine extension lock invalid")
        name, version, digest, _license = parts
        if (
            name not in _APPROVED_EXTENSIONS.values()
            or name in entries
            or not re.fullmatch(r"[0-9a-f]{10}", version)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            raise EngineUnavailable("engine extension lock invalid")
        entries[name] = version, digest
    if set(entries) != set(_APPROVED_EXTENSIONS.values()):
        raise EngineUnavailable("engine extension lock incomplete")
    directory = _directory(extension_dir / f"v{duckdb.__version__}" / f"linux_{arch}")
    checked: dict[str, tuple[Path, str]] = {}
    for alias in requested:
        name = _APPROVED_EXTENSIONS[alias]
        version, digest = entries[name]
        binary = directory / f"{name}.duckdb_extension"
        if binary.is_symlink() or not binary.is_file():
            raise EngineUnavailable("engine extension missing")
        with binary.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != digest:
            raise EngineUnavailable("engine extension digest mismatch")
        checked[name] = binary, version
    return checked


def _verify(
    con: duckdb.DuckDBPyConnection, spec: SnapshotSpec, directories: list[str], spill: str
) -> None:
    # The native allowed_directories type is LIST. Avoid comparing the formatted
    # duckdb_settings() string for paths with commas, quotes or brackets.
    expected = {
        "enable_external_access": False,
        "lock_configuration": True,
        "autoload_known_extensions": False,
        "autoinstall_known_extensions": False,
        "allow_community_extensions": False,
        "allow_unsigned_extensions": False,
        "allow_persistent_secrets": False,
        "allowed_configs": [],
        "allowed_directories": directories,
        "memory_limit": _display_mib(spec.memory_mib),
        "max_temp_directory_size": _display_mib(spec.temp_quota_mib if spill else 0),
        "threads": spec.threads,
        "temp_directory": spill,
        "TimeZone": "UTC",
        "preserve_insertion_order": spec.role == "server",
    }
    for name, value in expected.items():
        row = con.execute(f"SELECT current_setting({_literal(name)})").fetchone()
        if row is None or row[0] != value:
            raise EngineUnavailable("engine configuration self-check failed")


def open_locked_snapshot(
    spec: SnapshotSpec,
    *,
    postgres_mount: PreparedPostgres | None = None,
    lake_mount: _NativeLake | None = None,
) -> duckdb.DuckDBPyConnection:
    """Create a unique phase-one snapshot instance, or fail closed.

    Optional one-use typed PostgreSQL proof; never a general SQL callback.
    No production registry or cached secret is installed here. Every instance
    is independently verified and locked before it is returned.
    """
    con: duckdb.DuckDBPyConnection | None = None
    native_lake: _NativeLake | None = None
    try:
        directories, spill = _paths(spec)
        if lake_mount is not None:
            from .lake_mount import _NativeLake as NativeLake

            if type(lake_mount) is not NativeLake:
                raise EngineUnavailable("typed lake mount required")
            native_lake = lake_mount
            if postgres_mount is not None:
                raise EngineUnavailable("combined mount unavailable")
            # DuckDB canonicalizes allowed_directories order. Preserve exact
            # ordered self-check by supplying the canonical sorted list.
            directories = sorted([*directories, *native_lake.directories(spec)])
        extension_dir = _directory(spec.extension_dir)
        if (
            type(spec.threads) is not int
            or not 1 <= spec.threads <= 64
            or type(spec.memory_mib) is not int
            or type(spec.temp_quota_mib) is not int
            or not set(spec.preload) <= _APPROVED_EXTENSIONS.keys()
            or len(spec.preload) != len(set(spec.preload))
        ):
            raise EngineUnavailable("engine configuration invalid")
        verified = _verified_preloads(extension_dir, spec.preload)
        con = duckdb.connect(
            ":memory:",
            config={
                "extension_directory": str(extension_dir),
                "autoinstall_known_extensions": "false",
                "autoload_known_extensions": "false",
                "allow_community_extensions": "false",
                "allow_unsigned_extensions": "false",
                "allow_persistent_secrets": "false",
                "memory_limit": f"{spec.memory_mib}MiB",
                "temp_directory": spill,
                "max_temp_directory_size": f"{spec.temp_quota_mib if spill else 0}MiB",
                "preserve_insertion_order": str(spec.role == "server").lower(),
            },
        )
        for binary, _version in verified.values():
            # Load the exact verified path, not an alias or filesystem search.
            con.execute(f"LOAD {_literal(str(binary))}")
        loaded = {
            row[0]: row[1]
            for row in con.execute(
                "SELECT extension_name, extension_version FROM duckdb_extensions() WHERE loaded"
            ).fetchall()
        }
        expected_loaded = set(verified)
        if not expected_loaded <= loaded.keys() <= (_BUILTIN_EXTENSIONS | expected_loaded):
            raise EngineUnavailable("engine extension self-check failed")
        if any(loaded[name] != version for name, (_, version) in verified.items()):
            raise EngineUnavailable("engine extension version mismatch")
        con.execute(f"SET threads = {spec.threads}")
        # ICU is statically loaded in the locked wheel; TimeZone is not accepted
        # in connect(config=...) in 2.0.1, but can be set here before locking.
        con.execute("SET TimeZone = 'UTC'")
        con.execute(f"SET allowed_directories = [{', '.join(map(_literal, directories))}]")
        if postgres_mount is not None:
            if "postgres" not in spec.preload:
                raise EngineUnavailable("verified postgres preload required")
            from datafoundation.connect.postgres_attach import attach_prepared

            attach_prepared(con, spec.tenant_id, postgres_mount)
        if native_lake is not None:
            native_lake.attach(con, spec)
        con.execute("SET enable_external_access = false")
        con.execute("SET lock_configuration = true")
        _verify(con, spec, directories, spill)
        if native_lake is not None and con.execute(
            "SELECT current_setting('pg_connection_limit')"
        ).fetchone() != (2,):
            raise EngineUnavailable("lake connection budget self-check failed")
        return con
    except Exception:
        if native_lake is not None:
            native_lake.discard()
        if postgres_mount is not None:
            postgres_mount.discard()
        if con is not None:
            try:
                con.close()
            except Exception:
                logging.getLogger(__name__).error("engine cleanup failed")
                raise EngineCleanupFailed("engine cleanup failed") from None
        raise EngineUnavailable("engine instance could not be created") from None
