"""Private owned writer spill directory; no caller path or closure boolean.

Only the actual C writer mount lifecycle creates this spill and removes it
after real native/peer/guard/CA/path cleanup. Legacy worker spill ownership
is unchanged. A failed or replaced directory is preserved, never reused.
"""

from __future__ import annotations

import os
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path

from .factory import EngineCleanupFailed, EngineUnavailable, SnapshotSpec
from .worker import _parent


@dataclass(repr=False)
class _OwnedWriterSpill:
    parent: Path = field(repr=False)
    parent_fd: int = field(repr=False)
    parent_identity: tuple[int, int]
    name: str = field(repr=False)
    identity: tuple[int, int]
    _closed: bool = False

    @classmethod
    def create(cls, spec: SnapshotSpec) -> _OwnedWriterSpill:
        parent = _parent(spec)
        try:
            fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            raise EngineUnavailable("writer spill parent unavailable") from None
        created = False
        try:
            st = os.fstat(fd)
            if (
                not stat.S_ISDIR(st.st_mode)
                or st.st_uid != os.geteuid()
                or stat.S_IMODE(st.st_mode) & 0o022
                or not shutil.rmtree.avoids_symlink_attacks
            ):
                raise EngineUnavailable("writer spill parent unavailable")
            name = str(spec.job_id)
            # Never take ownership of a previously existing task path.
            os.mkdir(name, mode=0o700, dir_fd=fd)
            created = True
            item = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (
                not stat.S_ISDIR(item.st_mode)
                or item.st_uid != os.geteuid()
                or stat.S_IMODE(item.st_mode) != 0o700
            ):
                raise EngineCleanupFailed("writer spill ownership unconfirmed")
            return cls(parent, fd, (st.st_dev, st.st_ino), name, (item.st_dev, item.st_ino))
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                raise EngineCleanupFailed("writer spill descriptor close unconfirmed") from None
            if created:
                # Directory exists but ownership observation is uncertain.
                # Preserve for explicit synthetic/operator recovery.
                raise EngineCleanupFailed("writer spill ownership unconfirmed") from None
            raise EngineUnavailable("writer spill directory unavailable") from None

    def _remove_after_mount_cleanup(self) -> None:
        """Called only in C's actual successfully closed resource finally."""
        if self._closed:
            raise EngineCleanupFailed("writer spill cleanup unconfirmed")
        try:
            st = os.fstat(self.parent_fd)
            if (st.st_dev, st.st_ino) != self.parent_identity or self.parent.resolve(
                strict=True
            ) != self.parent:
                raise EngineCleanupFailed("writer spill parent changed")
            now = os.stat(self.parent, follow_symlinks=False)
            if not stat.S_ISDIR(now.st_mode) or (now.st_dev, now.st_ino) != self.parent_identity:
                raise EngineCleanupFailed("writer spill parent changed")
            item = os.stat(self.name, dir_fd=self.parent_fd, follow_symlinks=False)
            if (
                not stat.S_ISDIR(item.st_mode)
                or (item.st_dev, item.st_ino) != self.identity
                or item.st_uid != os.geteuid()
                or stat.S_IMODE(item.st_mode) != 0o700
                or not shutil.rmtree.avoids_symlink_attacks
            ):
                raise EngineCleanupFailed("writer spill ownership changed")
            # FD-based traversal inside the actual owned parent; no caller
            # path. The deployment must exclude untrusted writers to parent.
            shutil.rmtree(self.name, dir_fd=self.parent_fd)
            try:
                os.stat(self.name, dir_fd=self.parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise EngineCleanupFailed("writer spill absence unconfirmed")
            os.close(self.parent_fd)
            self._closed = True
        except BaseException:
            # Never silently retry removal of a same-name replacement. Keep
            # charge and descriptors as owned until explicit recovery.
            raise EngineCleanupFailed("writer spill cleanup unconfirmed") from None
