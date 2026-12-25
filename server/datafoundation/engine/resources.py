"""Measured process cgroup memory limit, never host RAM or an assumed mount root."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

_ESCAPED = {"040": " ", "011": "\t", "012": "\n", "134": "\\"}


def _absolute(raw: str) -> PurePosixPath:
    if not raw.startswith("/") or "\x00" in raw or "//" in raw:
        raise ValueError("invalid cgroup path")
    if any(part in (".", "..") for part in raw.split("/")):
        raise ValueError("invalid cgroup path")
    return PurePosixPath(raw)


def _mount_path(raw: str) -> PurePosixPath:
    def decode(match: re.Match[str]) -> str:
        return _ESCAPED[match.group(1)]

    # mountinfo escapes exactly these four characters; a stray escape means
    # the path could not be interpreted unambiguously.
    if re.search(r"\\(?!040|011|012|134)", raw):
        raise ValueError("invalid mount information")
    return _absolute(re.sub(r"\\(040|011|012|134)", decode, raw))


def _memory_cgroup(text: str) -> tuple[str, PurePosixPath]:
    unified: list[PurePosixPath] = []
    legacy: list[PurePosixPath] = []
    for line in text.splitlines():
        hierarchy, controllers, path = line.split(":", 2)
        if hierarchy == "0" and not controllers:
            unified.append(_absolute(path))
        elif "memory" in controllers.split(","):
            legacy.append(_absolute(path))
    # A hybrid hierarchy can have a unified CPU/system controller but only
    # legacy memory. Prefer an explicitly assigned memory controller in v1.
    if len(legacy) == 1:
        return "cgroup", legacy[0]
    if not legacy and len(unified) == 1:
        return "cgroup2", unified[0]
    raise ValueError("memory cgroup unknown")


def _root_mounts(text: str, version: str) -> list[PurePosixPath]:
    result: list[PurePosixPath] = []
    for line in text.splitlines():
        before, after = line.split(" - ", 1)
        left, right = before.split(), after.split()
        if len(left) < 6 or len(right) < 3:
            raise ValueError("invalid mount information")
        if right[0] != version:
            continue
        if version == "cgroup" and "memory" not in right[2].split(","):
            continue
        root, target = _mount_path(left[3]), _mount_path(left[4])
        # A subtree-only mount may hide more restrictive ancestors. Do not
        # infer its parent limit or identify an unrelated container root.
        if root == PurePosixPath("/"):
            result.append(target)
    return result


def _hierarchy_limit(root: PurePosixPath, path: PurePosixPath, version: str) -> int | None:
    directory = Path(root, path.relative_to("/"))
    root_dir = Path(root)
    filename = "memory.max" if version == "cgroup2" else "memory.limit_in_bytes"
    limits: list[int] = []
    while True:
        # Actual kernel cgroup directory and file, not a symlink to an unrelated
        # host cgroup or a guessed parent directory.
        if directory.resolve(strict=True) != directory or not directory.is_dir():
            raise ValueError("invalid cgroup mount")
        item = directory / filename
        try:
            if item.is_symlink():
                raise ValueError("invalid cgroup limit")
            value = item.read_text().strip()
        except FileNotFoundError:
            # The kernel's top-level unified cgroup has no memory.max; unlike
            # intermediate nodes, the root itself is intrinsically unlimited.
            if version == "cgroup2" and directory == root_dir:
                break
            raise
        if not (version == "cgroup2" and value == "max"):
            if not value.isascii() or not value.isdecimal() or not 0 < int(value):
                raise ValueError("invalid cgroup limit")
            number = int(value)
            # Linux v1's page-aligned huge integer denotes unlimited.
            if number < 2**60:
                limits.append(number)
        if directory == root_dir:
            break
        directory = directory.parent
    return min(limits) if limits else None


def measured_memory_limit_bytes(proc_self: Path = Path("/proc/self")) -> int | None:
    """Return the minimum visible complete-hierarchy finite bound or unknown.

    If no full cgroup mount is available, the process has moved, any limit is
    malformed, or inspection fails, capability admission must fail closed.
    """
    try:
        first = (proc_self / "cgroup").read_text()
        version, path = _memory_cgroup(first)
        mounts = _root_mounts((proc_self / "mountinfo").read_text(), version)
        if not mounts:
            return None
        found = [_hierarchy_limit(root, path, version) for root in mounts]
        if (proc_self / "cgroup").read_text() != first or not found or len(set(found)) != 1:
            return None
        return found[0]
    except (OSError, ValueError, OverflowError, RuntimeError):
        return None
