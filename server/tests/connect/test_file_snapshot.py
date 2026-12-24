from __future__ import annotations

import hashlib
from pathlib import Path
from uuid import uuid4

import pytest

from datafoundation.connect.files.preflight import FileFailure
from datafoundation.connect.files.snapshot import Selection, land_confirmed
from datafoundation.engine.factory import SnapshotSpec, open_locked_snapshot


@pytest.mark.req("06:C-30")
@pytest.mark.security
def test_csv_actual_worker_locked_parquet(tmp_path: Path) -> None:
    tenant, source, version, job = uuid4(), uuid4(), uuid4(), uuid4()
    root = tmp_path.resolve()
    for rel in (f"incoming/{tenant}", f"files/{tenant}", f"tmp/worker/{tenant}", "extensions"):
        (root / rel).mkdir(parents=True)
    raw = root / "incoming" / str(tenant) / f"{version}.upload"
    data = b"customerId,amount,valid\n0001,1.25,true\n0012,2,false\n"
    raw.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    spec = SnapshotSpec(root, root / "extensions", tenant, role="worker", job_id=job)
    with pytest.raises(FileFailure, match="file_parse_failed"):
        land_confirmed(
            spec, source, version, size=len(data), sha256="0" * 64, selections=(Selection("test"),)
        )
    # Failed digest leaves no published snapshot; use a new task identity.
    spec = SnapshotSpec(root, root / "extensions", tenant, role="worker", job_id=uuid4())
    result = land_confirmed(
        spec, source, version, size=len(data), sha256=digest, selections=(Selection("test"),)
    )
    assert result[0].rows == 2
    assert result[0].columns == (
        ("customer_id", "string"),
        ("amount", "decimal"),
        ("valid", "boolean"),
    )
    output = root / result[0].path
    assert output.stat().st_mode & 0o777 == 0o400
    assert output.read_bytes()[:4] == b"PAR1"
    con = open_locked_snapshot(SnapshotSpec(root, root / "extensions", tenant))
    try:
        assert con.execute(
            "SELECT customer_id,valid FROM read_parquet(?) ORDER BY customer_id", [str(output)]
        ).fetchall() == [("0001", True), ("0012", False)]
    finally:
        con.close()
    with pytest.raises(FileFailure, match="worker_required"):
        land_confirmed(
            SnapshotSpec(root, root / "extensions", tenant),
            source,
            version,
            size=len(data),
            sha256=digest,
            selections=(Selection("test"),),
        )
