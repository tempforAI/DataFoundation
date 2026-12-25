"""One locked snapshot instance and owned spill directory per worker task.

The worker's existing task scheduler supplies concurrency limits. This internal
helper creates no lake/source attachments and accepts no user-controlled path.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

import duckdb

from .factory import EngineCleanupFailed, EngineUnavailable, SnapshotSpec, open_locked_snapshot

if TYPE_CHECKING:
    from datafoundation.connect.postgres_attach import PreparedPostgres


def _parent(spec: SnapshotSpec) -> Path:
    if (
        spec.role != "worker"
        or not isinstance(spec.tenant_id, UUID)
        or not isinstance(spec.job_id, UUID)
    ):
        raise EngineUnavailable("worker snapshot identity invalid")
    parent = spec.data_dir / "tmp" / "worker" / str(spec.tenant_id)
    if not parent.is_absolute() or parent.resolve(strict=True) != parent or not parent.is_dir():
        raise EngineUnavailable("worker spill parent unavailable")
    return parent


@contextmanager
def worker_snapshot(
    spec: SnapshotSpec, *, postgres_mount: PreparedPostgres | None = None
) -> Iterator[duckdb.DuckDBPyConnection]:
    """Create exclusively, close native instance, then remove only owned spill.

    Never reclaim a pre-existing task directory. A failed factory or native
    close is uncertain cleanup: preserve spill for explicit recovery.
    """
    try:
        parent = _parent(spec)
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except Exception:
        raise EngineUnavailable("worker spill parent unavailable") from None
    try:
        name = str(spec.job_id)
        try:
            os.mkdir(name, mode=0o700, dir_fd=fd)
            owned = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except Exception:
            raise EngineUnavailable("worker spill directory unavailable") from None
        # The native factory validates the absolute path and binds permissions.
        connection = (
            open_locked_snapshot(spec, postgres_mount=postgres_mount)
            if postgres_mount is not None
            else open_locked_snapshot(spec)
        )
        try:
            yield connection
        finally:
            try:
                connection.close()
            except Exception:
                raise EngineCleanupFailed("worker instance close failed") from None
            # Check identity before deletion. A stale task never removes a
            # replacement directory. rmtree uses fd-based traversal on Linux.
            try:
                current = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if (
                    (current.st_dev, current.st_ino) != (owned.st_dev, owned.st_ino)
                    or not stat.S_ISDIR(current.st_mode)
                    or not shutil.rmtree.avoids_symlink_attacks
                ):
                    raise EngineUnavailable("worker spill ownership changed")
                shutil.rmtree(name, dir_fd=fd)
            except Exception:
                raise EngineUnavailable("worker spill cleanup failed") from None
    finally:
        os.close(fd)


async def await_owned_thread[**P, T](
    function: Callable[P, T], *args: P.args, **kwargs: P.kwargs
) -> T:
    """Hold caller-owned lifetime until native work and its cleanup complete.

    asyncio cancellation cannot terminate a running thread. Retain admission
    even if lease loss/timeout/shutdown cancels the handler. The caller owns
    any late filesystem result and its explicit orphan recovery.
    """
    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not worker.cancelled():
            worker.exception()
        raise
