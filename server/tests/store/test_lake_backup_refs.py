"""Synthetic file atoms; no actual lake/PG opening or backup execution."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from uuid import UUID

import pytest

from datafoundation.store.lake_backup_inventory import LakeInventoryInvalid
from datafoundation.store.lake_backup_refs import (
    FileReference,
    fingerprint_reference,
    retained_reference_inventory_unavailable,
)

_TENANT = UUID("3f8bccc5-b1e0-4c81-b06f-dd0df67e36b4")


def _sample(tmp_path: Path) -> tuple[Path, FileReference]:
    path = tmp_path / "lake" / str(_TENANT) / "table" / "small.parquet"
    path.parent.mkdir(parents=True, mode=0o700)
    path.write_bytes(b"synthetic")
    return path, FileReference(_TENANT, path.relative_to(tmp_path).as_posix(), 9)


def _fingerprint(tmp_path: Path, ref: FileReference) -> str:
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return fingerprint_reference(fd, ref, expected_uid=os.geteuid()).sha256
    finally:
        os.close(fd)


def test_typed_file_hash_and_size(tmp_path: Path) -> None:
    _, ref = _sample(tmp_path)
    assert _fingerprint(tmp_path, ref) == hashlib.sha256(b"synthetic").hexdigest()
    with pytest.raises(LakeInventoryInvalid):
        _fingerprint(tmp_path, FileReference(_TENANT, ref.path, 10))


def test_linked_or_wrong_tenant_reference(tmp_path: Path) -> None:
    path, ref = _sample(tmp_path)
    alias = path.with_name("alias.parquet")
    os.link(path, alias)
    with pytest.raises(LakeInventoryInvalid):
        _fingerprint(tmp_path, ref)
    alias.unlink()
    path.unlink()
    alias.write_bytes(b"synthetic")
    path.symlink_to(alias)
    with pytest.raises(LakeInventoryInvalid):
        _fingerprint(tmp_path, ref)
    with pytest.raises(LakeInventoryInvalid):
        FileReference(UUID(int=1), ref.path, ref.size)


def test_directory_replacement_and_size_change(tmp_path: Path) -> None:
    path, ref = _sample(tmp_path)
    original = path.parent
    moved = original.with_name("moved")
    original.rename(moved)
    original.symlink_to(moved, target_is_directory=True)
    with pytest.raises(LakeInventoryInvalid):
        _fingerprint(tmp_path, ref)


def test_missing_history_witness_is_not_a_backup() -> None:
    with pytest.raises(LakeInventoryInvalid):
        retained_reference_inventory_unavailable()
