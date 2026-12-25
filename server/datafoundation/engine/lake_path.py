"""Actual local-directory prerequisites for a future DuckLake factory.

No extension attachment, directory creation, mount modification or write probe.
Server requires OS-level readonly flags on the actual tenant lake and file
mounts; a config string or DuckLake READ_ONLY alone is not proof. Worker
requires owned private directories on a writable filesystem. The future
factory must recheck these paths at attach/lock and use the existing gateway.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from datafoundation.engine.factory import EngineCleanupFailed, EngineUnavailable
from datafoundation.store.lake_catalog import LakeCatalogIdentity

Role = Literal["server", "worker"]
Area = Literal["lake", "files"]


def _invalid() -> EngineUnavailable:
    return EngineUnavailable("lake directory verification failed")


@dataclass(frozen=True)
class DirectoryWitness:
    area: Area
    path: Path = field(repr=False)
    dev: int
    ino: int
    readonly: bool


@dataclass(frozen=True)
class LakePathWitness:
    role: Role
    lake: DirectoryWitness = field(repr=False)
    files: DirectoryWitness = field(repr=False)


def _open_dir(name: Path | str, *, parent: int | None = None) -> int:
    """Open only the actual directory, never follow a leaf symlink."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    return os.open(name, flags, dir_fd=parent)


def _witness(fd: int, path: Path, role: Role, area: Area) -> DirectoryWitness:
    st = os.fstat(fd)
    if (
        not stat.S_ISDIR(st.st_mode)
        or st.st_uid != os.geteuid()
        or stat.S_IMODE(st.st_mode) != 0o700
    ):
        raise _invalid()
    readonly = bool(os.fstatvfs(fd).f_flag & os.ST_RDONLY)
    if role == "server" and not readonly or role == "worker" and readonly:
        raise _invalid()
    # Actual native attach/capacity and worker permissions are checked by
    # their later read/write operation; this is not a write authorization.
    return DirectoryWitness(area, path, st.st_dev, st.st_ino, readonly)


@contextmanager
def open_verified_lake_paths(
    root: Path,
    identity: LakeCatalogIdentity,
    role: Role,
) -> Iterator[LakePathWitness]:
    """Hold actual directory descriptors for the duration of a future attach.

    The root is a trusted deployment Path, not a path from a metadata row or
    user request. Production will additionally enforce the fixed /data root.
    The synthetic independent test may choose its own isolated root.
    """
    owned: list[int] = []
    try:
        try:
            if (
                role not in ("server", "worker")
                or not root.is_absolute()
                or root.resolve(strict=True) != root
            ):
                raise _invalid()
            base = _open_dir(root)
            owned.append(base)
            witnesses: dict[Area, DirectoryWitness] = {}
            areas: tuple[Area, ...] = ("lake", "files")
            for area in areas:
                branch = _open_dir(area, parent=base)
                owned.append(branch)
                tenant_dir = _open_dir(str(identity.tenant_id), parent=branch)
                owned.append(tenant_dir)
                witnesses[area] = _witness(
                    tenant_dir, root / area / str(identity.tenant_id), role, area
                )
        except (OSError, RuntimeError) as exc:
            if isinstance(exc, EngineUnavailable):
                raise
            raise _invalid() from None
        # Never reinterpret a caller's native attach/write error as a path
        # error. Only setup is translated; context cleanup still runs.
        yield LakePathWitness(role, witnesses["lake"], witnesses["files"])
    finally:
        unconfirmed = False
        for fd in reversed(owned):
            try:
                os.close(fd)
            except OSError:
                unconfirmed = True
        if unconfirmed:
            raise EngineCleanupFailed("lake directory cleanup failed") from None


def recheck_lake_paths(
    root: Path, identity: LakeCatalogIdentity, previous: LakePathWitness
) -> None:
    """Compare current names/inodes/mount modes against the held proof."""
    with open_verified_lake_paths(root, identity, previous.role) as now:
        if now != previous:
            raise _invalid()
