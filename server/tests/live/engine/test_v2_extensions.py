"""V2 extension probes through the real hash-verified production factory."""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import duckdb
import pytest

from datafoundation.engine.factory import EngineUnavailable, SnapshotSpec
from tests.engine.probe import EngineProbe

pytestmark = pytest.mark.live
TENANT = UUID(int=71)


@pytest.fixture
def spec(tmp_path: Path) -> SnapshotSpec:
    directory = Path(os.environ.get("DF_TEST_ENGINE_EXT_DIR", "/opt/df/duckdb_extensions"))
    if not directory.is_dir():
        pytest.skip("preinstalled official extensions and lock required")
    (tmp_path / "files" / str(TENANT)).mkdir(parents=True)
    return SnapshotSpec(tmp_path, directory.resolve(), TENANT)


@pytest.fixture
def httpfs(spec: SnapshotSpec) -> Iterator[duckdb.DuckDBPyConnection]:
    with EngineProbe.locked(replace(spec, preload=("httpfs",))) as conn:
        assert conn.execute(
            "SELECT type FROM duckdb_secret_types() WHERE type='s3'"
        ).fetchone() == ("s3",)
        yield conn


@pytest.mark.req("08:S-01")
def test_all_locked_native_preloads(spec: SnapshotSpec) -> None:
    with EngineProbe.locked(
        replace(spec, preload=("postgres", "mysql", "ducklake", "excel", "httpfs"))
    ) as conn:
        assert conn.execute("SELECT 1").fetchone() == (1,)
        # Force each requested extension to have loaded before the lock.
        assert conn.execute("SELECT current_setting('lock_configuration')").fetchone() == (True,)


@pytest.mark.req("08:S-02")
@pytest.mark.parametrize("sql", ["INSTALL httpfs", "LOAD httpfs"])
def test_install_and_late_load_denied(spec: SnapshotSpec, sql: str) -> None:
    with EngineProbe.locked(spec) as conn, pytest.raises(duckdb.PermissionException):
        conn.execute(sql)


@pytest.mark.req("08:S-02")
def test_late_path_load_denied(spec: SnapshotSpec) -> None:
    binary = next((spec.extension_dir / "v2.0.1").glob("*/httpfs.duckdb_extension"))
    with EngineProbe.locked(spec) as conn, pytest.raises(duckdb.PermissionException):
        conn.execute(f"LOAD '{binary}'")


@pytest.mark.req("08:S-02")
@pytest.mark.parametrize(
    "url", ["https://example.invalid/file.csv", "s3://invalid-bucket/file.parquet"]
)
def test_remote_reads_denied_even_with_httpfs_loaded(
    httpfs: duckdb.DuckDBPyConnection, url: str
) -> None:
    sql = "SELECT * FROM read_csv(?)" if url.endswith(".csv") else "SELECT * FROM read_parquet(?)"
    with pytest.raises(duckdb.PermissionException):
        httpfs.execute(sql, [url])


@pytest.mark.req("08:S-02")
def test_temporary_secret_is_finding_persistence_denied(httpfs: duckdb.DuckDBPyConnection) -> None:
    httpfs.execute("CREATE SECRET s (TYPE s3, KEY_ID 'test', SECRET 'synthetic')")
    with pytest.raises(duckdb.InvalidInputException, match="Persistent secrets are disabled"):
        httpfs.execute("CREATE PERSISTENT SECRET s2 (TYPE s3, KEY_ID 'test', SECRET 'synthetic')")


@pytest.mark.req("08:S-02")
def test_hash_changed_lock_fails_before_loading(spec: SnapshotSpec, tmp_path: Path) -> None:
    bad = tmp_path / "bad-extensions"
    bad.mkdir()
    lock = (spec.extension_dir / "duckdb-extensions.lock").read_text()
    (bad / "duckdb-extensions.lock").write_text(lock)
    # A deliberately non-extension byte string cannot pass its approved hash.
    import platform

    arch = {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine()]
    directory = bad / "v2.0.1" / f"linux_{arch}"
    directory.mkdir(parents=True)
    (directory / "httpfs.duckdb_extension").write_bytes(b"tampered")
    with (
        pytest.raises(EngineUnavailable),
        EngineProbe.locked(replace(spec, extension_dir=bad, preload=("httpfs",))),
    ):
        pytest.fail("tampered extension must never load")
