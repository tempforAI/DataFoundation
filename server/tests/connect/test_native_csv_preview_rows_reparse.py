"""One same-upload CSV skip/header contract through the original preview worker.

Only a tiny owned synthetic upload and three distinct worker jobs are used.
Assertions concern real preview metadata, source preservation and spill cleanup,
not returned data values, landing, queue execution, registration or deployment.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from uuid import UUID

import duckdb
import pytest

from datafoundation.connect.files.preflight import FileFailure
from datafoundation.connect.files.routes import ReparseBody
from datafoundation.connect.files.task import _preview
from datafoundation.engine.factory import SnapshotSpec


def _identity(path: Path) -> tuple[int, int, int, int, int]:
    current = path.stat()
    return (
        current.st_dev,
        current.st_ino,
        current.st_mode,
        current.st_size,
        current.st_mtime_ns,
    )


@pytest.mark.req("06:C-30")
def test_native_csv_preview_reparse_skip_rows_and_header(tmp_path: Path) -> None:
    tenant, version = UUID(int=1301), UUID(int=1302)
    data = "导出说明\ncode;qty\nA;7\nB;9\n".encode("utf-8")
    assert duckdb.__version__ == "2.0.1"
    assert 0 < len(data) <= 256
    digest = hashlib.sha256(data).hexdigest()
    root = tmp_path.resolve()
    incoming = root / "incoming" / str(tenant)
    files = root / "files" / str(tenant)
    spill_parent = root / "tmp" / "worker" / str(tenant)
    extensions = root / "extensions"
    for directory in (incoming, files, spill_parent, extensions):
        directory.mkdir(parents=True)
    original = incoming / f"{version}.upload"
    with original.open("xb") as stream:
        assert stream.write(data) == len(data)
    identity = _identity(original)

    for job, skip_rows, header in (
        (UUID(int=1303), 0, True),
        (UUID(int=1304), 1, True),
        (UUID(int=1305), 1, False),
    ):
        body = ReparseBody.model_validate(
            {
                "options": {
                    "encoding": "utf-8",
                    "delimiter": ";",
                    "skip_rows": skip_rows,
                    "header": header,
                    "format": None,
                    "sheets": [],
                }
            }
        )
        options = body.options.options()
        expected_options = {
            "encoding": "utf-8",
            "delimiter": ";",
            "skip_rows": skip_rows,
            "header": header,
            "format_hint": None,
            "sheets": [],
        }
        assert options.json() == expected_options
        spec = SnapshotSpec(root, extensions, tenant, role="worker", job_id=job)
        assert spec.preload == ()
        spill = spill_parent / str(job)
        assert not spill.exists()
        assert list(spill_parent.iterdir()) == []
        assert list(files.iterdir()) == []
        assert list(extensions.iterdir()) == []
        assert original.read_bytes() == data
        assert _identity(original) == identity

        # The unmodified preview builds its own original SnapshotSpec and uses
        # worker_snapshot with natural CSV empty preload. Nothing is injected.
        if skip_rows == 0:
            with pytest.raises(FileFailure) as caught:
                _preview(root, extensions, tenant, version, job, len(data), digest, options)
            assert (caught.value.code, caught.value.limit) == (
                "file_parse_failed",
                "inconsistent_columns",
            )
        else:
            result = _preview(root, extensions, tenant, version, job, len(data), digest, options)
            columns = (
                (("code", "string"), ("qty", "integer"))
                if header
                else (("col_1", "string"), ("col_2", "string"))
            )
            assert result == (
                "csv",
                "utf-8",
                None,
                [
                    {
                        "name": "CSV",
                        "hidden": False,
                        "selected": True,
                        "rows": 2 if header else 3,
                        "cols": 2,
                        "columns": [
                            {"name": name, "type": kind, "logical_type": kind}
                            for name, kind in columns
                        ],
                    }
                ],
            )

        # A successful preview and the exact business failure both release the
        # owned staging area, and neither operation writes a dataset snapshot.
        assert original.read_bytes() == data
        assert hashlib.sha256(original.read_bytes()).hexdigest() == digest
        assert _identity(original) == identity
        assert list(original.parent.iterdir()) == [original]
        assert options.json() == expected_options
        assert not spill.exists()
        assert list(spill_parent.iterdir()) == []
        assert list(files.iterdir()) == []
        assert list(extensions.iterdir()) == []
        assert not list(root.rglob("*.parquet"))
