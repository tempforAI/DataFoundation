"""Actual locked Excel extension rereads generated safe OOXML artifact."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from uuid import uuid4

import pytest

from datafoundation.connect.files.snapshot import _excel_rows
from datafoundation.engine.factory import SnapshotSpec
from datafoundation.engine.worker import worker_snapshot
from datafoundation.gateway.exports.xlsx import write_xlsx

pytestmark = pytest.mark.live


@pytest.mark.security
@pytest.mark.req("15:V-23")
def test_real_xlsx_export_locked_excel_reader(tmp_path: Path) -> None:
    extensions = Path(os.environ.get("DF_TEST_ENGINE_EXT_DIR", "/opt/df/duckdb_extensions"))
    if not (extensions / "duckdb-extensions.lock").is_file():
        pytest.skip("verified engine extensions unavailable")
    tenant, job = uuid4(), uuid4()
    (tmp_path / "files" / str(tenant)).mkdir(parents=True)
    (tmp_path / "tmp" / "worker" / str(tenant)).mkdir(parents=True)
    artifact = write_xlsx(
        tmp_path,
        tenant,
        ["id", "text"],
        [
            ("9007199254740999", "=cmd"),
            ("-2", "<>&"),
            ("0", "\tformula"),
        ],
    )
    spec = SnapshotSpec(tmp_path, extensions, tenant, role="worker", job_id=job, preload=("excel",))
    with worker_snapshot(spec) as con:
        # Incoming export is not in DuckDB's allowlisted directories; only copy
        # our synthetic artifact into its owned worker spill for readback.
        spill = tmp_path / "tmp" / "worker" / str(tenant) / str(job) / "proof.xlsx"
        shutil.copyfile(tmp_path / artifact.relative, spill)
        rows = list(_excel_rows(con, spill, "Export"))
        assert rows == [
            ["id", "text"],
            ["9007199254740999", "'=cmd"],
            ["'-2", "<>&"],
            ["0", "'\tformula"],
        ]
    assert not (tmp_path / "tmp" / "worker" / str(tenant) / str(job)).exists()
