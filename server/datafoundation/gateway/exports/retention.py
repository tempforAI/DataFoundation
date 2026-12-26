"""Tenant export retention; deletion respects deployment backup advisory lock."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from uuid import UUID

from datafoundation.engine.worker import await_owned_thread
from datafoundation.store import Tx

from .files import _NAME, Artifact, ExportFileError, _directory, _filename, discard_artifact


def _remove(root: Path, tenant: UUID, artifact: Artifact) -> None:
    # Missing file in an existing validated directory is already removed; never
    # follow a symlink, accept replacement content or touch another tenant path.
    name = _filename(tenant, artifact.relative)
    with _directory(root, tenant, create=False) as directory:
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return
    discard_artifact(root, tenant, artifact)


@dataclass(frozen=True)
class _Orphan:
    name: str
    device: int
    inode: int
    mtime_ns: int
    ctime_ns: int
    size: int


def _scan(root: Path, tenant: UUID, cutoff_ns: int, limit: int) -> tuple[_Orphan, ...]:
    candidates = []
    try:
        with _directory(root, tenant, create=False) as directory:
            with os.scandir(directory) as entries:
                for entry in islice(entries, 1000):
                    if not _NAME.fullmatch(entry.name):
                        continue
                    info = entry.stat(follow_symlinks=False)
                    if (
                        stat.S_ISREG(info.st_mode)
                        and info.st_nlink == 1
                        and info.st_uid == os.geteuid()
                        and info.st_mode & 0o777 == 0o400
                        and info.st_mtime_ns <= cutoff_ns
                    ):
                        candidates.append(
                            _Orphan(
                                entry.name,
                                info.st_dev,
                                info.st_ino,
                                info.st_mtime_ns,
                                info.st_ctime_ns,
                                info.st_size,
                            )
                        )
                    if len(candidates) >= limit:
                        break
    except (ExportFileError, OSError):
        # Missing/unavailable directory or uncertain identity is not deletion.
        return ()
    return tuple(candidates)


def _unlink_orphan(root: Path, tenant: UUID, candidate: _Orphan) -> bool:
    with _directory(root, tenant, create=False) as directory:
        info = os.stat(candidate.name, dir_fd=directory, follow_symlinks=False)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o777 != 0o400
            or (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)
            != (
                candidate.device,
                candidate.inode,
                candidate.mtime_ns,
                candidate.ctime_ns,
                candidate.size,
            )
        ):
            return False
        os.unlink(candidate.name, dir_fd=directory)
        os.fsync(directory)
        return True


async def _orphans(tx: Tx, root: Path, tenant: UUID, limit: int) -> int:
    # Never remove an unreferenced file while an active export may still be
    # between native completion and its mandatory audited metadata commit.
    if await tx.fetchval(
        "SELECT EXISTS(SELECT 1 FROM df.exports WHERE tenant_id=$1 "
        "AND status IN ('queued','running'))",
        tenant,
    ):
        return 0
    cutoff = await tx.fetchval("SELECT extract(epoch FROM clock_timestamp()-interval '24 hours')")
    candidates = await await_owned_thread(
        _scan, root, tenant, int(float(cutoff) * 1_000_000_000), limit
    )
    if not candidates:
        return 0
    prefix = f"incoming/{tenant}/exports/"
    referenced = {
        row["file_path"]
        for row in await tx.fetch(
            "SELECT file_path FROM df.exports WHERE tenant_id=$1 AND file_path=ANY($2::text[])",
            tenant,
            [prefix + candidate.name for candidate in candidates],
        )
    }
    deleted = 0
    for candidate in candidates:
        if prefix + candidate.name in referenced:
            continue
        try:
            if await await_owned_thread(_unlink_orphan, root, tenant, candidate):
                deleted += 1
        except (ExportFileError, OSError):
            continue
    return deleted


async def _reconcile_terminal(tx: Tx, tenant: UUID) -> int:
    """Recover queue-canceled/crash states without granting file availability."""
    count = await tx.fetchval(
        """WITH stale AS (
          SELECT e.id, j.status AS job_status, j.finished_at AS job_finished
          FROM df.exports e LEFT JOIN df.df_jobs j
            ON j.id=e.job_id AND j.tenant_id=e.tenant_id
          WHERE e.tenant_id=$1 AND e.status IN ('queued','running')
            AND (j.status IN ('canceled','failed','done')
                 OR (j.id IS NULL AND e.created_at<clock_timestamp()-interval '24 hours'))
          ORDER BY e.created_at,e.id LIMIT 500 FOR UPDATE OF e SKIP LOCKED
        ), settled AS (
          UPDATE df.exports e SET
            status=CASE WHEN stale.job_status='canceled' THEN 'canceled' ELSE 'failed' END,
            error_code=CASE WHEN stale.job_status='canceled' THEN 'query_canceled'
                            ELSE 'internal_error' END,
            finished_at=coalesce(stale.job_finished,clock_timestamp()),
            download_token_hash=NULL,download_expires_at=NULL
          FROM stale WHERE e.id=stale.id RETURNING e.id
        ) SELECT count(*) FROM settled""",
        tenant,
    )
    return int(count)


async def cleanup_exports(tx: Tx, root: Path, tenant: UUID, *, limit: int = 5) -> dict[str, int]:
    """Delete <=5 expired immutable files and old tombstone rows in tenant tx.

    The maintenance caller must only use its actual tenant context; backup
    takes this same advisory key. A failed/unknown filesystem identity remains
    in metadata and is retried/inspected rather than claiming deletion.
    """
    if not isinstance(tenant, UUID) or type(limit) is not int or not 1 <= limit <= 5:
        raise ValueError("invalid export retention scope")
    if (
        await tx.fetchval("SELECT pg_try_advisory_xact_lock_shared(df.advisory_key('df_backup'))")
        is not True
    ):
        return {"deleted": 0, "rows": 0, "failed": 0, "orphan": 0, "reconciled": 0, "skipped": 1}
    reconciled = await _reconcile_terminal(tx, tenant)
    rows = await tx.fetch(
        """SELECT id,file_path,file_sha256,byte_size,row_count,truncated
        FROM df.exports e WHERE tenant_id=$1 AND file_deleted_at IS NULL
          AND status='succeeded' AND finished_at<=clock_timestamp()-interval '24 hours'
          AND file_path IS NOT NULL AND NOT EXISTS (
             SELECT 1 FROM df.exports o WHERE o.tenant_id=e.tenant_id
             AND o.file_path=e.file_path AND o.id<>e.id AND o.file_deleted_at IS NULL)
        ORDER BY finished_at,id LIMIT $2 FOR UPDATE SKIP LOCKED""",
        tenant,
        limit,
    )
    deleted = 0
    failed = 0
    for row in rows:
        try:
            if not isinstance(row["file_sha256"], str) or type(row["byte_size"]) is not int:
                raise ExportFileError("export metadata invalid")
            await await_owned_thread(
                _remove,
                root,
                tenant,
                Artifact(
                    row["file_path"],
                    row["file_sha256"],
                    row["row_count"] or 0,
                    row["byte_size"],
                    row["truncated"],
                ),
            )
        except (ExportFileError, OSError, ValueError, TypeError):
            failed += 1
            continue
        await tx.execute(
            """UPDATE df.exports SET file_deleted_at=clock_timestamp(),
            download_token_hash=NULL,download_expires_at=NULL WHERE id=$1 AND tenant_id=$2""",
            row["id"],
            tenant,
        )
        deleted += 1
    count = await tx.fetchval(
        """WITH selected AS (
          SELECT id FROM df.exports WHERE tenant_id=$1
            AND status IN ('succeeded','failed','canceled')
            AND finished_at<=clock_timestamp()-interval '30 days'
            AND (file_path IS NULL OR file_deleted_at IS NOT NULL)
          ORDER BY finished_at,id LIMIT 500 FOR UPDATE SKIP LOCKED
        ), removed AS (DELETE FROM df.exports WHERE id IN (SELECT id FROM selected) RETURNING id)
        SELECT count(*) FROM removed""",
        tenant,
    )
    orphan = await _orphans(tx, root, tenant, limit)
    return {
        "deleted": deleted,
        "rows": int(count),
        "failed": failed,
        "orphan": orphan,
        "reconciled": reconciled,
        "skipped": 0,
    }
