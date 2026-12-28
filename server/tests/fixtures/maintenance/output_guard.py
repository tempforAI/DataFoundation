"""Refuse to overwrite maintenance output whose origin is not proven.

Only an empty destination or the exact frozen file set of a previous default
T1 generation is reusable. This helper reads existing files; it never changes
them. Unknown content, including a nonempty stub directory, is preserved.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path, PurePosixPath


class OutputDirectoryError(ValueError):
    """The destination cannot safely be reused for fixture generation."""


def _check_destination_path(root: Path) -> None:
    """Inspect existing directory components without following a directory alias."""
    if ".." in root.parts:
        raise OutputDirectoryError("产出目录路径未规范")
    absolute = root.absolute()
    for component in (*reversed(absolute.parents), absolute):
        try:
            mode = component.lstat().st_mode
        except FileNotFoundError:
            break
        if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
            raise OutputDirectoryError("产出目录路径包含链接或非目录项")


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _frozen(expected_dir: Path) -> list[dict[str, str]]:
    profiles: list[dict[str, str]] = []
    for name in ("eval", "s10k", "s1m", "s10m"):
        expected: dict[str, str] = {}
        for line in (expected_dir / f"{name}.sha256").read_text(encoding="utf-8").splitlines():
            if not line:
                continue
            fields = line.split()
            if len(fields) != 2:
                raise OutputDirectoryError("冻结清单格式不明")
            digest, relative = fields
            path = PurePosixPath(relative)
            if (
                len(digest) != 64
                or any(char not in "0123456789abcdef" for char in digest)
                or path.is_absolute()
                or "\\" in relative
                or relative != path.as_posix()
                or any(part in (".", "..") for part in path.parts)
                or not (
                    relative in ("manifest.json", "anomalies.json", "problems.json")
                    or re.fullmatch(r"(?:raw|dwd|dws|src)/[a-z][a-z0-9_]*\.parquet", relative)
                )
                or relative in expected
            ):
                raise OutputDirectoryError("冻结清单格式不明")
            expected[relative] = digest
        if "manifest.json" not in expected:
            raise OutputDirectoryError("冻结清单缺少生成清单")
        profiles.append(expected)
    return profiles


def _inventory(root: Path, files: set[str], directories: set[str]) -> set[str]:
    found: set[str] = set()
    pending = [(root, "")]
    while pending:
        current, prefix = pending.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                relative = f"{prefix}/{entry.name}" if prefix else entry.name
                if entry.is_symlink():
                    raise OutputDirectoryError("目录包含链接，不能确认归属")
                if entry.is_dir(follow_symlinks=False):
                    if relative == "stub":
                        with os.scandir(entry.path) as children:
                            if next(children, None) is not None:
                                raise OutputDirectoryError("保留已有装载块，请使用新空目录")
                    elif relative in directories:
                        pending.append((Path(entry.path), relative))
                    else:
                        raise OutputDirectoryError("目录包含未知子目录")
                elif entry.is_file(follow_symlinks=False) and relative in files:
                    found.add(relative)
                else:
                    raise OutputDirectoryError("目录包含未确认归属的文件")
    return found


def reusable_outputs(out_dir: str, expected_dir: str) -> list[str]:
    """Return only proven old outputs, or refuse before any generation writes.

    The old profile is identified independently of the requested new profile,
    seed or tenant. Empty known layer directories may remain after a cross-tier
    run. A nonempty stub is never interpreted, replaced or removed.
    """
    root = Path(out_dir)
    try:
        _check_destination_path(root)
        if not root.exists():
            return []
        if not root.is_dir():
            raise OutputDirectoryError("产出路径不是目录")
        if next(root.iterdir(), None) is None:
            return []
        manifest = root / "manifest.json"
        if manifest.is_symlink() or not manifest.is_file():
            raise OutputDirectoryError("非空目录没有可确认的生成清单")
        profiles = _frozen(Path(expected_dir))
        manifest_digest = _digest(manifest)
        matches = [profile for profile in profiles if profile["manifest.json"] == manifest_digest]
        if len(matches) != 1:
            raise OutputDirectoryError("旧产出不匹配原冻结档")
        expected = matches[0]
        directories = {
            parent.as_posix()
            for profile in profiles
            for relative in profile
            for parent in PurePosixPath(relative).parents
            if parent != PurePosixPath(".")
        }
        files = set(expected)
        if _inventory(root, files, directories) != files:
            raise OutputDirectoryError("旧产出文件集合不完整")
        if any(_digest(root / relative) != digest for relative, digest in expected.items()):
            raise OutputDirectoryError("旧产出内容与原冻结档不一致")
        return sorted(files)
    except (OSError, UnicodeError) as exc:
        raise OutputDirectoryError("无法只读确认产出目录及冻结清单") from exc
