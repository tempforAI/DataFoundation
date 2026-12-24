"""Real DuckDB worker scope and owned-directory cleanup regressions."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest

from datafoundation.engine.factory import EngineUnavailable, SnapshotSpec
from datafoundation.engine.worker import worker_snapshot

TENANT = UUID(int=30)
OTHER = UUID(int=31)
JOB = UUID(int=32)


@pytest.fixture
def worker_spec(tmp_path: Path) -> SnapshotSpec:
    for tenant in (TENANT, OTHER):
        (tmp_path / "files" / str(tenant)).mkdir(parents=True)
        (tmp_path / "tmp" / "worker" / str(tenant)).mkdir(parents=True)
    ext = tmp_path / "extensions"
    ext.mkdir()
    return SnapshotSpec(tmp_path, ext, TENANT, role="worker", job_id=JOB)


def _spill(spec: SnapshotSpec) -> Path:
    return spec.data_dir / "tmp" / "worker" / str(spec.tenant_id) / str(spec.job_id)


@pytest.mark.req("08:S-05")
def test_worker_native_instance_closes_then_removes_only_owned_spill(
    worker_spec: SnapshotSpec,
) -> None:
    foreign = _spill(replace(worker_spec, tenant_id=OTHER))
    foreign.mkdir()
    (foreign / "keep").write_text("foreign", encoding="utf-8")
    with worker_snapshot(worker_spec) as conn:
        assert conn.execute("SELECT current_setting('temp_directory')").fetchone() == (
            str(_spill(worker_spec)),
        )
        conn.execute("CREATE TABLE local_task(x INT)")
        (_spill(worker_spec) / "synthetic.tmp").write_text("scratch", encoding="utf-8")
    assert not _spill(worker_spec).exists()
    assert (foreign / "keep").read_text() == "foreign"
    with worker_snapshot(worker_spec) as conn:
        assert conn.execute(
            "SELECT count(*) FROM duckdb_tables() WHERE table_name='local_task'"
        ).fetchone() == (0,)


@pytest.mark.req("08:S-05")
def test_worker_error_and_preexisting_directory(worker_spec: SnapshotSpec) -> None:
    with pytest.raises(RuntimeError, match="task failed"), worker_snapshot(worker_spec):
        raise RuntimeError("task failed")
    assert not _spill(worker_spec).exists()
    _spill(worker_spec).mkdir()
    marker = _spill(worker_spec) / "keep"
    marker.write_text("old", encoding="utf-8")
    with pytest.raises(EngineUnavailable), worker_snapshot(worker_spec):
        pytest.fail("must not reuse a previous task's directory")
    assert marker.read_text() == "old"


@pytest.mark.req("08:S-05")
def test_factory_failure_retains_uncertain_spill_for_recovery(worker_spec: SnapshotSpec) -> None:
    broken = replace(worker_spec, preload=("not_approved",))
    with pytest.raises(EngineUnavailable), worker_snapshot(broken):
        pytest.fail("missing factory should fail closed")
    assert _spill(worker_spec).is_dir()


@pytest.mark.req("08:S-03")
def test_replaced_spill_is_not_deleted(worker_spec: SnapshotSpec) -> None:
    foreign = _spill(replace(worker_spec, tenant_id=OTHER))
    foreign.mkdir()
    (foreign / "keep").write_text("foreign", encoding="utf-8")
    with pytest.raises(EngineUnavailable), worker_snapshot(worker_spec):
        owned = _spill(worker_spec)
        owned.rename(owned.with_name("old"))
        owned.symlink_to(foreign, target_is_directory=True)
    assert _spill(worker_spec).is_symlink()
    assert (foreign / "keep").read_text() == "foreign"


@pytest.mark.req("08:S-05")
def test_worker_real_spill_query_and_cleanup(worker_spec: SnapshotSpec) -> None:
    # Native grouping beyond a 256 MiB buffer, with 2 GiB bounded spill.
    worker = replace(worker_spec, memory_mib=256)
    with worker_snapshot(worker) as conn:
        result = conn.execute(
            "SELECT count(*) FROM (SELECT i, count(*) FROM range(30000000) t(i) GROUP BY i)"
        ).fetchone()
        assert result == (30000000,)
        assert conn.execute("SELECT 42").fetchone() == (42,)
    assert not _spill(worker).exists()
