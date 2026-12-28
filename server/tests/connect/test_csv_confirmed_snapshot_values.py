"""Normal confirmed CSV values through the original locked snapshot factories.

One owned temporary upload and one first-time Parquet output only. This does
not exercise dataset registration, the queue, or a production read-only mount.
"""

from __future__ import annotations

import hashlib
import stat
from datetime import date
from pathlib import Path
from uuid import UUID

import duckdb
import pytest

from datafoundation.connect.files.routes import ReparseBody
from datafoundation.connect.files.snapshot import Selection, land_confirmed
from datafoundation.connect.files.task import _preview
from datafoundation.engine.factory import SnapshotSpec, open_locked_snapshot


@pytest.mark.req("06:C-30")
def test_confirmed_csv_options_preserve_physical_values(tmp_path: Path) -> None:
    assert duckdb.__version__ == "2.0.1"
    tenant, source, version, preview_job, landing_job = (
        UUID(int=value) for value in range(501, 506)
    )
    root = tmp_path.resolve()
    incoming = root / "incoming" / str(tenant)
    files = root / "files" / str(tenant)
    spill_parent = root / "tmp" / "worker" / str(tenant)
    extensions = root / "extensions"
    for directory in (incoming, files, spill_parent, extensions):
        directory.mkdir(parents=True)

    # Entirely fictional, bounded input; the first two lines are not records.
    data = (
        "测试说明\n"
        "仅作合成\n"
        "001;茶;2026年12月24日\n"
        "002;米;2026年12月25日\n"
    ).encode("gb18030")
    assert 0 < len(data) <= 256
    digest = hashlib.sha256(data).hexdigest()
    original = incoming / f"{version}.upload"
    with original.open("xb") as stream:
        assert stream.write(data) == len(data)
    original_stat = original.stat()
    original_identity = (
        original_stat.st_dev,
        original_stat.st_ino,
        original_stat.st_mode,
        original_stat.st_size,
        original_stat.st_mtime_ns,
    )

    options = ReparseBody.model_validate(
        {
            "options": {
                "encoding": "gb18030",
                "delimiter": ";",
                "skip_rows": 2,
                "header": False,
                "format": None,
                "sheets": [],
            }
        }
    ).options.options()
    assert options.json() == {
        "encoding": "gb18030",
        "delimiter": ";",
        "skip_rows": 2,
        "header": False,
        "format_hint": None,
        "sheets": [],
    }

    preview = _preview(root, extensions, tenant, version, preview_job, len(data), digest, options)
    assert preview == (
        "csv",
        "gb18030",
        None,
        [
            {
                "name": "CSV",
                "hidden": False,
                "selected": True,
                "rows": 2,
                "cols": 3,
                "columns": [
                    {"name": "col_1", "type": "string", "logical_type": "string"},
                    {"name": "col_2", "type": "string", "logical_type": "string"},
                    {"name": "col_3", "type": "date", "logical_type": "date"},
                ],
            }
        ],
    )
    assert original.read_bytes() == data
    assert list(spill_parent.iterdir()) == []
    assert list(files.iterdir()) == []

    destination = files / str(source) / str(version) / "csv_confirmed_values.parquet"
    assert not destination.parent.exists()
    worker_spec = SnapshotSpec(root, extensions, tenant, role="worker", job_id=landing_job)
    assert worker_spec.preload == ()
    outputs = land_confirmed(
        worker_spec,
        source,
        version,
        size=len(data),
        sha256=digest,
        selections=(Selection(name="csv_confirmed_values"),),
        encoding=options.encoding,
        delimiter=options.delimiter,
        skip_rows=options.skip_rows,
        header=options.header,
    )
    assert len(outputs) == 1
    output = outputs[0]
    assert (output.name, output.path, output.rows) == (
        "csv_confirmed_values",
        str(destination.relative_to(root)),
        2,
    )
    assert [
        (column.name, column.logical_type, column.engine_type)
        for column in output.column_specs
    ] == [
        ("col_1", "string", "VARCHAR"),
        ("col_2", "string", "VARCHAR"),
        ("col_3", "date", "DATE"),
    ]
    assert destination.is_file()
    assert stat.S_IMODE(destination.stat().st_mode) == 0o400
    assert destination.read_bytes()[:4] == b"PAR1"
    assert list(files.rglob("*.parquet")) == [destination]
    assert {item.name for item in destination.parent.parent.iterdir()} == {str(version)}
    assert list(spill_parent.iterdir()) == []
    assert original.read_bytes() == data

    # Original server-role factory, fixed columns and one bound owned path.
    connection = open_locked_snapshot(SnapshotSpec(root, extensions, tenant))
    try:
        rows = connection.execute(
            "SELECT col_1,col_2,col_3,typeof(col_1),typeof(col_2),typeof(col_3) "
            "FROM read_parquet(?) ORDER BY col_1",
            [str(destination)],
        ).fetchall()
    finally:
        connection.close()
    assert rows == [
        ("001", "茶", date(2026, 12, 24), "VARCHAR", "VARCHAR", "DATE"),
        ("002", "米", date(2026, 12, 25), "VARCHAR", "VARCHAR", "DATE"),
    ]

    final_stat = original.stat()
    assert (
        final_stat.st_dev,
        final_stat.st_ino,
        final_stat.st_mode,
        final_stat.st_size,
        final_stat.st_mtime_ns,
    ) == original_identity
    assert original.read_bytes() == data
    assert hashlib.sha256(original.read_bytes()).hexdigest() == digest
    assert list(spill_parent.iterdir()) == []
    assert list(extensions.iterdir()) == []
    assert list(incoming.iterdir()) == [original]
    assert list(files.rglob("*.parquet")) == [destination]
