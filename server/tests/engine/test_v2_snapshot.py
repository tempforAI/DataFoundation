"""Migration of V2 security probes applicable to tier-1 snapshots (08 §2.2).

The positive lake/catalog findings and equivalence/throughput measurements
require the later lake attachment and real deployment, not a fake production
ATTACH path. Positive findings here record the gateway's mandatory boundary.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from uuid import UUID

import duckdb
import pytest

from datafoundation.engine.factory import SnapshotSpec
from tests.engine.probe import EngineProbe

A = UUID(int=60)
B = UUID(int=61)


@pytest.fixture
def snapshot(tmp_path: Path) -> SnapshotSpec:
    ext = tmp_path / "extensions"
    ext.mkdir()
    for tenant in (A, B):
        (tmp_path / "files" / str(tenant)).mkdir(parents=True)
    return SnapshotSpec(tmp_path, ext, A)


@pytest.fixture
def locked(snapshot: SnapshotSpec) -> Iterator[duckdb.DuckDBPyConnection]:
    with EngineProbe.locked(snapshot) as conn:
        yield conn


@pytest.mark.security
@pytest.mark.req("08:S-02")
@pytest.mark.parametrize("reader", ["read_csv", "read_text", "read_blob", "glob"])
def test_arbitrary_file_denied(
    locked: duckdb.DuckDBPyConnection, snapshot: SnapshotSpec, reader: str
) -> None:
    file = snapshot.data_dir / "private.csv"
    file.write_text("x\n42\n", encoding="utf-8")
    with pytest.raises(duckdb.PermissionException):
        locked.execute(f"SELECT * FROM {reader}(?)", [str(file)])  # noqa: S608


@pytest.mark.security
@pytest.mark.req("08:S-02")
def test_file_name_replacement_scan_denied(
    locked: duckdb.DuckDBPyConnection, snapshot: SnapshotSpec
) -> None:
    file = snapshot.data_dir / "private.csv"
    file.write_text("x\n42\n", encoding="utf-8")
    with pytest.raises(duckdb.PermissionException):
        locked.execute(f"SELECT * FROM '{file}'")  # noqa: S608


@pytest.mark.security
@pytest.mark.req("08:S-02")
@pytest.mark.parametrize(
    "sql",
    [
        "SET profiling_output='profile.json'",
        "PRAGMA enable_profiling",
        "RESET threads",
    ],
)
def test_remaining_v2_lock_configuration_denials(
    locked: duckdb.DuckDBPyConnection, sql: str
) -> None:
    with pytest.raises(duckdb.InvalidInputException, match="configuration has been locked"):
        locked.execute(sql)


@pytest.mark.req("08:S-02")
def test_findings_require_gateway_to_exclude_direct_file_and_memory_access(
    locked: duckdb.DuckDBPyConnection, snapshot: SnapshotSpec
) -> None:
    own = snapshot.data_dir / "files" / str(A)
    path = own / "data.parquet"
    # OS volume read-only is a deployment requirement. In a writable fixture
    # DuckDB's allowed_directories does not prevent raw reads or writes.
    locked.execute(f"COPY (SELECT 42 AS x) TO '{path}' (FORMAT PARQUET)")
    assert locked.execute("SELECT x FROM read_parquet(?)", [str(path)]).fetchone() == (42,)
    locked.execute("ATTACH ':memory:' AS m")
    locked.execute("CREATE TABLE m.t AS SELECT 1 AS x")
    assert locked.execute("SELECT x FROM m.t").fetchone() == (1,)
    locked.execute("SET VARIABLE v = 1")
    locked.execute("SET search_path = 'm.main'")
    assert locked.execute("SELECT getvariable('v')").fetchone() == (1,)


@pytest.mark.security
@pytest.mark.req("08:S-02")
def test_cross_tenant_parquet_and_outside_copy_denied(
    locked: duckdb.DuckDBPyConnection, snapshot: SnapshotSpec
) -> None:
    foreign = snapshot.data_dir / "files" / str(B) / "foreign.parquet"
    with duckdb.connect(":memory:") as setup:
        setup.execute(f"COPY (SELECT 42 AS x) TO '{foreign}' (FORMAT PARQUET)")
    for path in (foreign, snapshot.data_dir / "files" / str(A) / ".." / str(B) / foreign.name):
        with pytest.raises(duckdb.PermissionException):
            locked.execute("SELECT x FROM read_parquet(?)", [str(path)])
    outside = snapshot.data_dir / "out.csv"
    with pytest.raises(duckdb.PermissionException):
        locked.execute(f"COPY (SELECT 42 AS x) TO '{outside}'")
    assert not outside.exists()


@pytest.mark.security
@pytest.mark.req("08:S-02")
def test_python_replacement_scan_and_extension_listing_denied(
    locked: duckdb.DuckDBPyConnection,
) -> None:
    secret_rel = locked.sql("SELECT 42 AS secret")  # noqa: F841
    with pytest.raises(duckdb.CatalogException):
        locked.execute("SELECT * FROM secret_rel")
    with pytest.raises(duckdb.PermissionException):
        locked.execute("SELECT * FROM duckdb_extensions()")


@pytest.mark.req("08:S-03")
def test_os_permissions_protect_snapshot_even_with_allowed_directory(
    snapshot: SnapshotSpec,
) -> None:
    own = snapshot.data_dir / "files" / str(A)
    own.chmod(0o555)
    try:
        with EngineProbe.locked(snapshot) as conn:
            with pytest.raises(duckdb.IOException):
                conn.execute(f"COPY (SELECT 1 AS x) TO '{own / 'new.csv'}'")
    finally:
        own.chmod(0o755)


@pytest.mark.req("08:S-06")
def test_no_native_statement_timeout(locked: duckdb.DuckDBPyConnection) -> None:
    names = locked.execute(
        "SELECT name FROM duckdb_settings() WHERE lower(name) LIKE '%timeout%'"
    ).fetchall()
    assert ("statement_timeout",) not in names


@pytest.mark.req("08:S-06")
def test_parent_interrupt_is_not_a_substitute_for_dedicated_cursor(
    locked: duckdb.DuckDBPyConnection,
) -> None:
    import threading
    import time

    cursor = locked.cursor()
    started = threading.Event()
    outcome: list[str] = []

    def run() -> None:
        started.set()
        try:
            cursor.execute("SELECT sum(hash(i)) FROM range(100000000000) r(i)").fetchone()
        except duckdb.InterruptException:
            outcome.append("interrupted")
        else:
            outcome.append("finished")

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert started.wait(1)
        time.sleep(0.15)
        locked.interrupt()
        thread.join(0.2)
        assert thread.is_alive()
    finally:
        cursor.interrupt()
        thread.join(3)
        if not thread.is_alive():
            cursor.close()
    assert not thread.is_alive()
    assert outcome == ["interrupted"]
    assert locked.execute("SELECT 42").fetchone() == (42,)
