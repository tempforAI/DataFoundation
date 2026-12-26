"""Phase-one factory checks using the repository's pinned DuckDB wheel."""

from dataclasses import replace
from pathlib import Path
from uuid import UUID

import duckdb
import pytest

from datafoundation.engine.factory import (
    EngineUnavailable,
    SnapshotSpec,
    _verify,
    open_locked_snapshot,
)

TENANT = UUID(int=1)
OTHER = UUID(int=2)
JOB = UUID(int=3)


@pytest.fixture
def spec(tmp_path: Path) -> SnapshotSpec:
    paths = [
        tmp_path / "files" / str(TENANT),
        tmp_path / "files" / str(OTHER),
        tmp_path / "tmp" / "worker" / str(TENANT) / str(JOB),
        tmp_path / "extensions",
    ]
    for path in paths:
        path.mkdir(parents=True)
    return SnapshotSpec(tmp_path, paths[-1], TENANT)


@pytest.mark.req("08:S-01")
@pytest.mark.req("16:SEP-2.2")
def test_locked_and_no_spill(spec: SnapshotSpec) -> None:
    with open_locked_snapshot(spec) as con:
        assert con.execute("SELECT current_setting('threads')").fetchone() == (2,)
        assert con.execute("SELECT current_setting('TimeZone')").fetchone() == ("UTC",)
        assert con.execute("SELECT current_setting('allowed_configs')").fetchone() == ([],)
        assert con.execute("SELECT current_setting('temp_directory')").fetchone() == ("",)
        assert con.execute("SELECT current_setting('allowed_directories')").fetchone() == (
            [f"{spec.data_dir / 'files' / str(TENANT)}/"],
        )


@pytest.mark.req("08:S-02")
@pytest.mark.parametrize(
    "sql",
    [
        "SET threads=8",
        "SET memory_limit='2GiB'",
        "SET enable_external_access=true",
        "SET allowed_directories=['/']",
        "SET autoload_known_extensions=true",
        "SET autoinstall_known_extensions=true",
        "SET allow_community_extensions=true",
        "SET temp_directory='/tmp'",
        "SET lock_configuration=false",
        "SET allow_persistent_secrets=true",
        "SET allow_unsigned_extensions=true",
        "SET allowed_configs=['memory_limit']",
        "INSTALL httpfs",
        "LOAD httpfs",
    ],
)
def test_lock_cannot_be_relaxed(spec: SnapshotSpec, sql: str) -> None:
    with open_locked_snapshot(spec) as con:
        with pytest.raises(duckdb.Error):
            con.execute(sql)


@pytest.mark.req("08:S-02")
def test_file_snapshot_only_own_directory(spec: SnapshotSpec) -> None:
    own = spec.data_dir / "files" / str(TENANT) / "a.csv"
    foreign = spec.data_dir / "files" / str(OTHER) / "a.csv"
    own.write_text("x\n1\n", encoding="utf-8")
    foreign.write_text("x\n2\n", encoding="utf-8")
    link = own.parent / "link.csv"
    link.symlink_to(foreign)
    traversal = own.parent / ".." / str(OTHER) / "a.csv"
    with open_locked_snapshot(spec) as con:
        assert con.execute("SELECT x FROM read_csv(?)", [str(own)]).fetchone() == (1,)
        for forbidden in (foreign, link, traversal):
            with pytest.raises(duckdb.Error):
                con.execute("SELECT x FROM read_csv(?)", [str(forbidden)])
        with pytest.raises(duckdb.Error):
            con.execute("COPY (SELECT 1) TO ?", [str(foreign.parent / "out.csv")])
        with pytest.raises(duckdb.Error):
            con.execute(f"ATTACH '{foreign.parent / 'forbidden.duckdb'}' AS forbidden")
        assert not (foreign.parent / "out.csv").exists()
        assert not (foreign.parent / "forbidden.duckdb").exists()


@pytest.mark.req("08:S-01")
def test_independent_instances(spec: SnapshotSpec) -> None:
    with open_locked_snapshot(spec) as a, open_locked_snapshot(replace(spec, tenant_id=OTHER)) as b:
        a.execute("CREATE TABLE isolation_test(x INT)")
        a.execute("INSERT INTO isolation_test VALUES (7)")
        assert a.execute("SELECT x FROM isolation_test").fetchone() == (7,)
        with pytest.raises(duckdb.Error):
            b.execute("SELECT x FROM isolation_test")


@pytest.mark.req("08:S-05")
def test_worker_temp_path_bound_to_tenant_and_job(spec: SnapshotSpec) -> None:
    with open_locked_snapshot(replace(spec, role="worker", job_id=JOB)) as con:
        expected = spec.data_dir / "tmp" / "worker" / str(TENANT) / str(JOB)
        assert con.execute("SELECT current_setting('temp_directory')").fetchone() == (
            str(expected),
        )
        assert con.execute("SELECT current_setting('preserve_insertion_order')").fetchone() == (
            False,
        )
        assert con.execute("SELECT current_setting('max_temp_directory_size')").fetchone() == (
            "2.0 GiB",
        )


@pytest.mark.req("08:S-02")
def test_reject_unknown_extension_and_invalid_worker(spec: SnapshotSpec) -> None:
    for invalid in (
        replace(spec, preload=("unknown",)),
        replace(spec, role="worker"),
        replace(spec, memory_mib=64),
        replace(spec, threads=9),
        replace(spec, role="worker", job_id=JOB, temp_quota_mib=0),
        replace(spec, role="worker", job_id=JOB, memory_mib=128),
    ):
        with pytest.raises(EngineUnavailable, match="engine instance could not be created"):
            open_locked_snapshot(invalid)


@pytest.mark.req("08:S-02")
def test_reject_symlink_directory(spec: SnapshotSpec) -> None:
    own = spec.data_dir / "files" / str(TENANT)
    own.rmdir()
    own.symlink_to(spec.data_dir / "files" / str(OTHER), target_is_directory=True)
    with pytest.raises(EngineUnavailable):
        open_locked_snapshot(spec)


@pytest.mark.req("08:S-01")
def test_missing_approved_extension_fails_closed(spec: SnapshotSpec) -> None:
    # An empty preinstalled extension directory cannot fall back to fetching.
    with pytest.raises(EngineUnavailable, match="engine instance could not be created"):
        open_locked_snapshot(replace(spec, preload=("httpfs",)))
    assert not list(spec.extension_dir.rglob("*.duckdb_extension"))
    with open_locked_snapshot(spec) as con:
        assert con.execute("SELECT 42").fetchone() == (42,)


@pytest.mark.req("08:S-01")
def test_self_check_rejects_configuration_mismatch(spec: SnapshotSpec) -> None:
    with open_locked_snapshot(spec) as con:
        # A real locked connection; mismatched expected setting must not pass.
        allowed = [f"{spec.data_dir / 'files' / str(TENANT)}/"]
        with pytest.raises(EngineUnavailable, match="engine configuration self-check failed"):
            _verify(con, replace(spec, threads=8), allowed, "")


@pytest.mark.req("08:S-02")
def test_allowed_directory_replaced_with_foreign_symlink_is_denied(spec: SnapshotSpec) -> None:
    own = spec.data_dir / "files" / str(TENANT)
    foreign = spec.data_dir / "files" / str(OTHER)
    (foreign / "foreign.csv").write_text("x\n99\n", encoding="utf-8")
    with open_locked_snapshot(spec) as con:
        # A late filesystem substitution must not expand the native allowlist.
        # Production volume permissions remain required regardless.
        own.rename(own.with_name("old"))
        own.symlink_to(foreign, target_is_directory=True)
        with pytest.raises(duckdb.Error):
            con.execute("SELECT x FROM read_csv(?)", [str(own / "foreign.csv")])
