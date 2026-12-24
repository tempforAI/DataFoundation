"""Phase-one file-snapshot instance factory (08 §2.1–2.2, §2.5).

Internal only: the locked connection is not a user-SQL authorization boundary.
The gateway and OS-level read-only mount remain mandatory. Source/lake attachment
and production instance management are intentionally not implemented here.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

import duckdb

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


def open_locked_snapshot(spec: SnapshotSpec) -> duckdb.DuckDBPyConnection:
    """Create a unique phase-one snapshot instance, or fail closed.

    No secret or attach mechanisms: P1-11/P2-01 must implement typed and
    tenant-bound attachment before that feature can be enabled. No arbitrary
    SQL initialization callback is accepted. Every instance is independent.
    """
    con: duckdb.DuckDBPyConnection | None = None
    try:
        directories, spill = _paths(spec)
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
        for name in spec.preload:
            # Values are selected from the fixed identifier allowlist above.
            con.execute(f"LOAD {name}")
        loaded = {
            row[0]
            for row in con.execute(
                "SELECT extension_name FROM duckdb_extensions() WHERE loaded"
            ).fetchall()
        }
        expected_loaded = {_APPROVED_EXTENSIONS[name] for name in spec.preload}
        if not expected_loaded <= loaded <= (_BUILTIN_EXTENSIONS | expected_loaded):
            raise EngineUnavailable("engine extension self-check failed")
        con.execute(f"SET threads = {spec.threads}")
        # ICU is statically loaded in the locked wheel; TimeZone is not accepted
        # in connect(config=...) in 2.0.1, but can be set here before locking.
        con.execute("SET TimeZone = 'UTC'")
        con.execute(f"SET allowed_directories = [{', '.join(map(_literal, directories))}]")
        con.execute("SET enable_external_access = false")
        con.execute("SET lock_configuration = true")
        _verify(con, spec, directories, spill)
        return con
    except Exception:
        if con is not None:
            try:
                con.close()
            except Exception:
                logging.getLogger(__name__).error("engine cleanup failed")
        raise EngineUnavailable("engine instance could not be created") from None
