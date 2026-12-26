"""Trusted immutable P112 Parquet snapshot bindings for the dedicated query cursor."""

from __future__ import annotations

import re
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

import duckdb

from .factory import EngineUnavailable

_DATASET = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
_VIEW = re.compile(r"^snap_[0-9a-f]{32}$")


@dataclass(frozen=True)
class FileIdentity:
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int


@dataclass(frozen=True)
class FileBinding:
    root: Path = field(repr=False)
    tenant: UUID
    source: UUID
    version: UUID
    dataset_id: UUID
    dataset_name: str
    identity: FileIdentity

    @property
    def relative(self) -> Path:
        return relative_file(self.tenant, self.source, self.version, self.dataset_name)

    @property
    def name(self) -> str:
        return f"snap_{self.dataset_id.hex}"

    @property
    def path(self) -> Path:
        return self.root / self.relative


def relative_file(tenant: UUID, source: UUID, version: UUID, name: str) -> Path:
    if any(
        not isinstance(value, UUID) for value in (tenant, source, version)
    ) or not _DATASET.fullmatch(name):
        raise EngineUnavailable("invalid snapshot identity")
    return Path("files") / str(tenant) / str(source) / str(version) / (name + ".parquet")


def inspect_file(root: Path, relative: Path) -> FileIdentity:
    if not root.is_absolute() or relative.is_absolute() or ".." in relative.parts:
        raise EngineUnavailable("invalid snapshot path")
    target = root / relative
    try:
        if root.resolve(strict=True) != root or target.resolve(strict=True) != target:
            raise EngineUnavailable("snapshot symlink denied")
        if any(char in str(target) for char in "*?[]"):
            raise EngineUnavailable("snapshot glob denied")
        value = target.stat(follow_symlinks=False)
        if (
            not stat.S_ISREG(value.st_mode)
            or value.st_mode & 0o222
            or value.st_nlink != 1
            or value.st_size < 1
        ):
            raise EngineUnavailable("snapshot not immutable")
        return FileIdentity(
            value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns
        )
    except OSError:
        raise EngineUnavailable("snapshot unavailable") from None


def check_bindings(tenant: UUID, bindings: tuple[FileBinding, ...]) -> None:
    if len(bindings) > 32 or len({binding.name for binding in bindings}) != len(bindings):
        raise EngineUnavailable("snapshot binding limit")
    for binding in bindings:
        if binding.tenant != tenant or not _VIEW.fullmatch(binding.name):
            raise EngineUnavailable("snapshot tenant mismatch")
        if inspect_file(binding.root, binding.relative) != binding.identity:
            raise EngineUnavailable("snapshot changed")


def install_file_views(
    cursor: duckdb.DuckDBPyConnection,
    tenant: UUID,
    bindings: tuple[FileBinding, ...],
    created: list[str],
    aborted: Callable[[], bool],
) -> None:
    check_bindings(tenant, bindings)
    for binding in bindings:
        if aborted():
            raise EngineUnavailable("query interrupted")
        # Path and relation identifier derive exclusively from the fixed data
        # root and validated tenant/source/version/name. No user SQL fragments.
        literal = str(binding.path).replace("'", "''")
        cursor.execute(
            f'CREATE TEMP VIEW "{binding.name}" AS SELECT * FROM '  # noqa: S608
            f"read_parquet('{literal}', hive_partitioning=false, union_by_name=false)"
        )
        created.append(binding.name)


def cleanup_file_views(cursor: duckdb.DuckDBPyConnection, created: list[str]) -> None:
    for name in reversed(created):
        if not _VIEW.fullmatch(name):
            raise EngineUnavailable("invalid snapshot cleanup")
        cursor.execute(f'DROP VIEW temp.main."{name}"')  # noqa: S608
