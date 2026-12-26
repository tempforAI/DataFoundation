"""File-only artifact boundary. No arbitrary path or formula-bearing CSV cell."""

from __future__ import annotations

import csv
import hashlib
import io
import os
import re
import secrets
import stat
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

MAX_ROWS = 1_000_000
MAX_BYTES = 1024 * 1024 * 1024
# Keep one native row from expanding into an unbounded Python CSV buffer.
MAX_ROW_CHARS = 8 * 1024 * 1024
_NAME = re.compile(r"[A-Za-z0-9_-]{22,64}\.(?:csv|xlsx)")


class ExportFileError(RuntimeError):
    pass


@dataclass(frozen=True)
class Artifact:
    relative: str
    sha256: str
    rows: int
    bytes: int
    truncated: bool
    truncated_by: str | None = None


def safe_cell(value: object) -> str:
    text = "" if value is None else str(value)
    if text.startswith(("=", "+", "-", "@", "\t", "\r")) or text.lstrip(" \t\r\n\ufeff").startswith(
        ("=", "+", "-", "@")
    ):
        return "'" + text
    return text


def _encode(row: Sequence[object]) -> bytes:
    stream = io.StringIO(newline="")
    cells = []
    total = 0
    for cell in row:
        text = safe_cell(cell)
        total += len(text)
        if total > MAX_ROW_CHARS:
            raise ExportFileError("export row exceeds memory bound")
        cells.append(text)
    csv.writer(stream, lineterminator="\r\n").writerow(cells)
    return stream.getvalue().encode("utf-8")


@contextmanager
def _directory(root: Path, tenant: UUID, *, create: bool) -> Iterator[int]:
    if not root.is_absolute() or root.resolve(strict=True) != root or not isinstance(tenant, UUID):
        raise ExportFileError("export path invalid")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(root, flags)
        try:
            for component in ("incoming", str(tenant), "exports"):
                if create:
                    try:
                        os.mkdir(component, mode=0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                next_fd = os.open(component, flags, dir_fd=fd)
                os.close(fd)
                fd = next_fd
            yield fd
        finally:
            os.close(fd)
    except OSError:
        raise ExportFileError("export path unavailable") from None


def _filename(tenant: UUID, relative: str) -> str:
    parts = relative.split("/")
    if len(parts) != 4 or parts[:3] != ["incoming", str(tenant), "exports"]:
        raise ExportFileError("export path invalid")
    if not _NAME.fullmatch(parts[3]):
        raise ExportFileError("export path invalid")
    return parts[3]


def write_csv(
    root: Path,
    tenant: UUID,
    columns: Sequence[str],
    rows: Iterable[Sequence[object]],
    *,
    max_rows: int = MAX_ROWS,
    max_bytes: int = MAX_BYTES,
) -> Artifact:
    if (
        type(max_rows) is not int
        or not 1 <= max_rows <= MAX_ROWS
        or type(max_bytes) is not int
        or not 3 <= max_bytes <= MAX_BYTES
        or not 1 <= len(columns) <= 1024
    ):
        raise ExportFileError("export bounds invalid")
    name = secrets.token_urlsafe(24) + ".csv"
    with _directory(root, tenant, create=True) as directory:
        fd = -1
        created = False
        try:
            fd = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=directory,
            )
            created = True
            with os.fdopen(fd, "wb") as stream:
                fd = -1
                header = b"\xef\xbb\xbf" + _encode(columns)
                if len(header) > max_bytes:
                    raise ExportFileError("export header exceeds bound")
                size = len(header)
                digest = hashlib.sha256(header)
                stream.write(header)
                count = 0
                truncated = False
                truncated_by = None
                for row in rows:
                    if count >= max_rows:
                        truncated = True
                        truncated_by = "rows"
                        break
                    if len(row) != len(columns):
                        raise ExportFileError("export row shape invalid")
                    encoded = _encode(row)
                    if len(encoded) > max_bytes - size:
                        truncated = True
                        truncated_by = "bytes"
                        break
                    stream.write(encoded)
                    digest.update(encoded)
                    size += len(encoded)
                    count += 1
                stream.flush()
                os.fsync(stream.fileno())
                os.fchmod(stream.fileno(), 0o400)
            os.fsync(directory)
            return Artifact(
                f"incoming/{tenant}/exports/{name}",
                digest.hexdigest(),
                count,
                size,
                truncated,
                truncated_by,
            )
        except BaseException:
            if fd != -1:
                os.close(fd)
            if created:
                try:
                    os.unlink(name, dir_fd=directory)
                except FileNotFoundError:
                    pass
            raise


def open_artifact(
    root: Path,
    tenant: UUID,
    relative: str,
    size: int,
    sha256: str,
) -> BinaryIO:
    """Open immutable same-tenant verified regular file; caller owns fd."""
    if (
        type(size) is not int
        or not 3 <= size <= MAX_BYTES
        or not re.fullmatch(r"[0-9a-f]{64}", sha256)
    ):
        raise ExportFileError("export metadata invalid")
    with _directory(root, tenant, create=False) as directory:
        fd = os.open(
            _filename(tenant, relative),
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
            dir_fd=directory,
        )
        stream = os.fdopen(fd, "rb")
        try:
            before = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_nlink != 1
                or before.st_mode & 0o277
                or before.st_size != size
                or hashlib.file_digest(stream, "sha256").hexdigest() != sha256
            ):
                raise ExportFileError("export file invalid")
            after = os.fstat(stream.fileno())
            if (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
                after.st_ctime_ns,
            ):
                raise ExportFileError("export file changed")
            stream.seek(0)
            return stream
        except BaseException:
            stream.close()
            raise


def discard_artifact(root: Path, tenant: UUID, artifact: Artifact) -> None:
    """Remove only a verified owned artifact; refuse changed path identity."""
    with open_artifact(root, tenant, artifact.relative, artifact.bytes, artifact.sha256) as stream:
        opened = os.fstat(stream.fileno())
        with _directory(root, tenant, create=False) as directory:
            name = _filename(tenant, artifact.relative)
            current = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
                raise ExportFileError("export ownership changed")
            os.unlink(name, dir_fd=directory)
            os.fsync(directory)
