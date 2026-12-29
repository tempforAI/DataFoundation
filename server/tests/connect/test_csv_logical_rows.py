"""Normal CSV logical rows through the unchanged preview and snapshot paths.

Only owned, tiny fictional uploads are used. These two cases preserve the
existing leading-width rejection and middle-empty-row behavior; they do not
exercise dataset registration, the queue, a database, or production mounts.
"""

from __future__ import annotations

import hashlib
import stat
from datetime import date
from pathlib import Path
from uuid import UUID

import duckdb
import pytest

from datafoundation.connect.files.preflight import FileFailure
from datafoundation.connect.files.routes import ReparseBody
from datafoundation.connect.files.snapshot import Selection, land_confirmed
from datafoundation.connect.files.task import _preview
from datafoundation.engine.factory import SnapshotSpec, open_locked_snapshot


def _identity(path: Path) -> tuple[int, int, int, int, int]:
    current = path.stat()
    return (
        current.st_dev,
        current.st_ino,
        current.st_mode,
        current.st_size,
        current.st_mtime_ns,
    )


def _owned_upload(
    tmp_path: Path, tenant: UUID, version: UUID, data: bytes
) -> tuple[Path, Path, Path, Path, Path]:
    assert duckdb.__version__ == "2.0.1"
    assert 0 < len(data) <= 256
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
    return root, extensions, original, files, spill_parent


@pytest.mark.req("06:C-30")
def test_csv_skip_zero_rejects_leading_narrow_row_without_snapshot(tmp_path: Path) -> None:
    tenant, version, job = (UUID(int=value) for value in (1101, 1102, 1103))
    data = b"ordinary note\ncode,item\n001,tea\n002,rice\n"
    root, extensions, original, files, spill_parent = _owned_upload(tmp_path, tenant, version, data)
    identity = _identity(original)
    digest = hashlib.sha256(data).hexdigest()
    options = ReparseBody.model_validate(
        {
            "options": {
                "encoding": "utf-8",
                "delimiter": ",",
                "skip_rows": 0,
                "header": True,
                "format": None,
                "sheets": [],
            }
        }
    ).options.options()
    assert options.json() == {
        "encoding": "utf-8",
        "delimiter": ",",
        "skip_rows": 0,
        "header": True,
        "format_hint": None,
        "sheets": [],
    }

    # Only the original business error counts; factory errors must fail.
    with pytest.raises(FileFailure) as caught:
        _preview(root, extensions, tenant, version, job, len(data), digest, options)
    assert (caught.value.code, caught.value.limit) == (
        "file_parse_failed",
        "inconsistent_columns",
    )
    assert _identity(original) == identity
    assert original.read_bytes() == data
    assert hashlib.sha256(original.read_bytes()).hexdigest() == digest
    assert list(original.parent.iterdir()) == [original]
    assert list(spill_parent.iterdir()) == []
    assert list(files.iterdir()) == []
    assert list(extensions.iterdir()) == []


@pytest.mark.req("06:C-30")
def test_csv_middle_empty_row_and_escaped_text_survive_first_snapshot(tmp_path: Path) -> None:
    tenant, source, version, preview_job, landing_job = (
        UUID(int=value) for value in range(1201, 1206)
    )
    data = b'code,item,day\n001,"O\'Brien says ""tea""",2026-01-02\n\n002,"rice, milk",2026-01-03\n'
    root, extensions, original, files, spill_parent = _owned_upload(tmp_path, tenant, version, data)
    identity = _identity(original)
    digest = hashlib.sha256(data).hexdigest()
    options = ReparseBody.model_validate(
        {
            "options": {
                "encoding": "utf-8",
                "delimiter": ",",
                "skip_rows": 0,
                "header": True,
                "format": None,
                "sheets": [],
            }
        }
    ).options.options()
    assert options.json() == {
        "encoding": "utf-8",
        "delimiter": ",",
        "skip_rows": 0,
        "header": True,
        "format_hint": None,
        "sheets": [],
    }
    assert _preview(root, extensions, tenant, version, preview_job, len(data), digest, options) == (
        "csv",
        "utf-8",
        None,
        [
            {
                "name": "CSV",
                "hidden": False,
                "selected": True,
                "rows": 3,
                "cols": 3,
                "columns": [
                    {"name": "code", "type": "string", "logical_type": "string"},
                    {"name": "item", "type": "string", "logical_type": "string"},
                    {"name": "day", "type": "date", "logical_type": "date"},
                ],
            }
        ],
    )
    assert original.read_bytes() == data
    assert _identity(original) == identity
    assert list(spill_parent.iterdir()) == []
    assert list(files.iterdir()) == []

    destination = files / str(source) / str(version) / "logical_rows.parquet"
    assert not destination.parent.exists()
    spec = SnapshotSpec(root, extensions, tenant, role="worker", job_id=landing_job)
    assert spec.preload == ()
    outputs = land_confirmed(
        spec,
        source,
        version,
        size=len(data),
        sha256=digest,
        selections=(Selection(name="logical_rows"),),
        encoding=options.encoding,
        delimiter=options.delimiter,
        skip_rows=options.skip_rows,
        header=options.header,
    )
    assert len(outputs) == 1
    output = outputs[0]
    assert (output.name, output.path, output.rows) == (
        "logical_rows",
        str(destination.relative_to(root)),
        3,
    )
    assert [
        (column.name, column.logical_type, column.engine_type) for column in output.column_specs
    ] == [
        ("code", "string", "VARCHAR"),
        ("item", "string", "VARCHAR"),
        ("day", "date", "DATE"),
    ]
    assert destination.is_file()
    assert stat.S_IMODE(destination.stat().st_mode) == 0o400
    assert destination.read_bytes()[:4] == b"PAR1"
    assert list(files.rglob("*.parquet")) == [destination]
    assert {item.name for item in destination.parent.parent.iterdir()} == {str(version)}
    assert list(spill_parent.iterdir()) == []
    assert original.read_bytes() == data
    assert _identity(original) == identity

    # A fixed SELECT over the one owned file, using the unchanged server factory.
    connection = open_locked_snapshot(SnapshotSpec(root, extensions, tenant))
    try:
        rows = connection.execute(
            "SELECT code,item,day,typeof(code),typeof(item),typeof(day) "
            "FROM read_parquet(?) ORDER BY code NULLS LAST",
            [str(destination)],
        ).fetchall()
    finally:
        connection.close()
    assert rows == [
        ("001", 'O\'Brien says "tea"', date(2026, 1, 2), "VARCHAR", "VARCHAR", "DATE"),
        ("002", "rice, milk", date(2026, 1, 3), "VARCHAR", "VARCHAR", "DATE"),
        (None, None, None, "VARCHAR", "VARCHAR", "DATE"),
    ]
    assert len(rows) == 3
    assert _identity(original) == identity
    assert original.read_bytes() == data
    assert hashlib.sha256(original.read_bytes()).hexdigest() == digest
    assert list(original.parent.iterdir()) == [original]
    assert list(spill_parent.iterdir()) == []
    assert list(extensions.iterdir()) == []
    assert list(files.rglob("*.parquet")) == [destination]
