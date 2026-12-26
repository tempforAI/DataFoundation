"""Synthetic lock parser unit tests; real binary loading is tested separately."""

from __future__ import annotations

import hashlib
import platform
from pathlib import Path

import pytest

from datafoundation.engine.factory import EngineUnavailable, _verified_preloads

_NAMES = ("ducklake", "excel", "httpfs", "mysql_scanner", "postgres_scanner")


@pytest.fixture
def lockdir(tmp_path: Path) -> Path:
    arch = {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine()]
    directory = tmp_path / "v2.0.1" / f"linux_{arch}"
    directory.mkdir(parents=True)
    lines = []
    for name in _NAMES:
        data = f"synthetic test fixture {name}".encode()
        (directory / f"{name}.duckdb_extension").write_bytes(data)
        lines.append(f"{name} 0123456789 {hashlib.sha256(data).hexdigest()} MIT")
    (tmp_path / "duckdb-extensions.lock").write_text("# synthetic fixture\n" + "\n".join(lines))
    return tmp_path


@pytest.mark.req("08:S-01")
def test_canonical_alias_lock_and_hash_verified(lockdir: Path) -> None:
    result = _verified_preloads(lockdir, ("postgres", "mysql", "httpfs"))
    assert set(result) == {"postgres_scanner", "mysql_scanner", "httpfs"}
    assert result["postgres_scanner"][1] == "0123456789"


@pytest.mark.req("08:S-02")
@pytest.mark.security
@pytest.mark.parametrize("kind", ["duplicate", "missing", "invalid", "digest", "symlink"])
def test_malformed_or_tampered_lock_rejected(lockdir: Path, kind: str) -> None:
    lock = lockdir / "duckdb-extensions.lock"
    lines = lock.read_text().splitlines()
    binary = next(lockdir.glob("v2.0.1/*/httpfs.duckdb_extension"))
    if kind == "duplicate":
        lock.write_text("\n".join([*lines, lines[-1]]))
    elif kind == "missing":
        lock.write_text("\n".join(lines[:-1]))
    elif kind == "invalid":
        lock.write_text("\n".join([*lines, "not enough columns"]))
    elif kind == "digest":
        binary.write_bytes(b"tampered")
    else:
        binary.unlink()
        binary.symlink_to(lock)
    with pytest.raises(EngineUnavailable):
        _verified_preloads(lockdir, ("httpfs",))
