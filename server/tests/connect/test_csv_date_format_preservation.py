"""C67: normal CSV date forms preserve inferred types and original text.

Each case owns a new upload, runs the real preview and same-version first
land_confirmed, and reads only that new Parquet through the locked factory.
Non-date forms are ordinary synthetic cell strings, not invalid CSV files.
This is CSV/shared-inference regression coverage, not XLSX end-to-end proof.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import stat
from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import duckdb
import pytest

from datafoundation.connect.files.service import UploadOptions
from datafoundation.connect.files.snapshot import Selection, land_confirmed
from datafoundation.connect.files.task import _preview
from datafoundation.engine.factory import SnapshotSpec, open_locked_snapshot

_Record = tuple[str, str, str, str]


@pytest.fixture
def date_forms_root(tmp_path: Path) -> Iterator[Path]:
    root = (tmp_path / "c67_date_forms").resolve()
    root.mkdir(mode=0o700)
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    try:
        yield root
    finally:
        shutil.rmtree(root)
        assert not root.exists()


def _identity(path: Path) -> tuple[int, int, int, int, int]:
    value = path.stat()
    return value.st_dev, value.st_ino, value.st_mode, value.st_size, value.st_mtime_ns


def _exercise(
    root: Path,
    records: list[_Record],
    expected_rows: list[tuple[Any, ...]],
    *,
    case: int,
    as_text: bool,
) -> None:
    assert duckdb.__version__ == "2.0.1"
    assert 1 <= case <= 12
    assert 1 <= len(records) <= 257
    assert list(root.iterdir()) == []
    tenant, source, version, preview_job, landing_job = (
        UUID(int=value) for value in range(6701, 6706)
    )
    incoming = root / "incoming" / str(tenant)
    files = root / "files" / str(tenant)
    spill_parent = root / "tmp" / "worker" / str(tenant)
    extensions = root / "extensions"
    for directory in (incoming, files, spill_parent, extensions):
        directory.mkdir(parents=True)

    # Fixed fields contain no CSV separator or embedded record boundary.
    data = (
        "RecordCode,EventDate,EventAt,amount\n"
        + "".join(",".join(record) + "\n" for record in records)
    ).encode("utf-8")
    assert 0 < len(data) <= 32768
    digest = hashlib.sha256(data).hexdigest()
    original = incoming / f"{version}.upload"
    with original.open("xb") as stream:
        assert stream.write(data) == len(data)
    original_identity = _identity(original)
    options = UploadOptions(
        encoding="utf-8",
        delimiter=",",
        skip_rows=0,
        header=True,
        format_hint="csv",
        sheets=(),
    )
    date_kind = "string" if as_text else "date"
    timestamp_kind = "string" if as_text else "timestamp"
    preview_columns = [
        {"name": "record_code", "type": "string", "logical_type": "string"},
        {"name": "event_date", "type": date_kind, "logical_type": date_kind},
        {"name": "event_at", "type": timestamp_kind, "logical_type": timestamp_kind},
        {"name": "amount", "type": "decimal", "logical_type": "decimal(7,3)"},
    ]
    preview = _preview(
        root, extensions, tenant, version, preview_job, len(data), digest, options
    )
    expected_preview = (
        "csv",
        "utf-8",
        None,
        [
            {
                "name": "CSV",
                "hidden": False,
                "selected": True,
                "rows": len(records),
                "cols": 4,
                "columns": preview_columns,
            }
        ],
    )
    assert preview[:3] == expected_preview[:3]
    assert len(preview[3]) == 1
    assert {key: value for key, value in preview[3][0].items() if key != "columns"} == {
        key: value for key, value in expected_preview[3][0].items() if key != "columns"
    }
    assert all(
        set(column) == {"name", "type", "logical_type"} for column in preview[3][0]["columns"]
    )
    assert [column["name"] for column in preview[3][0]["columns"]] == [
        column["name"] for column in preview_columns
    ]
    assert list(spill_parent.iterdir()) == []
    assert list(files.iterdir()) == []
    assert original.read_bytes() == data

    destination = files / str(source) / str(version) / "date_forms.parquet"
    assert not destination.parent.exists()
    worker_spec = SnapshotSpec(root, extensions, tenant, role="worker", job_id=landing_job)
    assert worker_spec.preload == ()
    outputs = land_confirmed(
        worker_spec,
        source,
        version,
        size=len(data),
        sha256=digest,
        selections=(Selection(name="date_forms"),),
        encoding=options.encoding,
        delimiter=options.delimiter,
        skip_rows=options.skip_rows,
        header=options.header,
    )
    assert len(outputs) == 1
    output = outputs[0]
    assert (output.name, output.path, output.rows) == (
        "date_forms",
        str(destination.relative_to(root)),
        len(records),
    )
    engine_types = (
        "VARCHAR",
        "VARCHAR" if as_text else "DATE",
        "VARCHAR" if as_text else "TIMESTAMP",
        "DECIMAL(7,3)",
    )
    actual_column_specs = [
        (column.name, column.logical_type, column.engine_type, column.label)
        for column in output.column_specs
    ]
    expected_column_specs = [
        ("record_code", "string", engine_types[0], "RecordCode"),
        ("event_date", date_kind, engine_types[1], "EventDate"),
        ("event_at", timestamp_kind, engine_types[2], "EventAt"),
        ("amount", "decimal(7,3)", engine_types[3], "amount"),
    ]
    assert [(name, label) for name, _, _, label in actual_column_specs] == [
        (name, label) for name, _, _, label in expected_column_specs
    ]
    assert destination.is_file()
    assert stat.S_IMODE(destination.stat().st_mode) == 0o400
    assert destination.read_bytes()[:4] == b"PAR1"
    parquet_identity = _identity(destination)
    parquet_digest = hashlib.sha256(destination.read_bytes()).hexdigest()

    # Fixed SELECT, bound self-created path, no SQL gateway or metadata store.
    connection = open_locked_snapshot(SnapshotSpec(root, extensions, tenant))
    try:
        cursor = connection.execute(
            "SELECT record_code,event_date,event_at,amount "
            "FROM read_parquet(?) ORDER BY record_code",
            [str(destination)],
        )
        physical = [(column[0], str(column[1])) for column in cursor.description or []]
        rows = cursor.fetchall()
    finally:
        connection.close()
    assert [name for name, _ in physical] == ["record_code", "event_date", "event_at", "amount"]
    expected_physical = list(
        zip(("record_code", "event_date", "event_at", "amount"), engine_types, strict=True)
    )
    assert _identity(destination) == parquet_identity
    assert hashlib.sha256(destination.read_bytes()).hexdigest() == parquet_digest
    assert original.read_bytes() == data
    assert hashlib.sha256(original.read_bytes()).hexdigest() == digest
    assert _identity(original) == original_identity
    assert list(incoming.iterdir()) == [original]
    assert list(spill_parent.iterdir()) == []
    assert list(extensions.iterdir()) == []
    parquet_paths = list(files.rglob("*.parquet"))
    assert parquet_paths == [destination]
    assert list(destination.parent.iterdir()) == [destination]
    assert list(destination.parent.parent.iterdir()) == [destination.parent]
    string_cells = sum(
        isinstance(value, str) and value == text
        for row, record in zip(rows, records, strict=True)
        for value, text in zip(row[:3], record[:3], strict=True)
    )
    # Record only the actually observed, safe counts after the real readback and file guards.
    print(
        "C67_DATE_FORMS "
        + json.dumps(
            {
                "case": case,
                "rows": len(rows),
                "columns": len(physical),
                "temporal_varchar_columns": sum(kind == "VARCHAR" for _, kind in physical[1:3]),
                "preserved_string_cells": string_cells,
                "parquet_files": len(parquet_paths),
            },
            sort_keys=True,
        )
    )
    # All original business expectations remain mandatory, after physical evidence.
    assert preview == expected_preview
    assert actual_column_specs == expected_column_specs
    assert physical == expected_physical
    assert rows == expected_rows
    assert string_cells == len(records) * (3 if as_text else 1)


@pytest.mark.req("06:C-30")
def test_csv_supported_date_and_timestamp_forms_remain_typed(date_forms_root: Path) -> None:
    records = [
        ("0001", "2026-01-02", "2026-01-02 01:02", "1.250"),
        ("0002", "2026/01/03", "2026/01/03 03:04:05", "-0.005"),
        ("0003", "2026年1月4日", "2026年1月4日 06:07", "1234"),
        ("0004", "2024年02月29日", "2024年02月29日 23:59:58", "0.100"),
        ("0005", "2026-1-05", "2026-1-05 09:10", "1.250"),
        ("0006", "2026-01-6", "2026-01-6 11:12:13", "-0.005"),
        ("0007", "2026/1/07", "2026/1/07 14:15", "1234"),
        ("0008", "2026/01/8", "2026/01/8 16:17:18", "0.100"),
    ]
    _exercise(
        date_forms_root,
        records,
        [
            ("0001", date(2026, 1, 2), datetime(2026, 1, 2, 1, 2), Decimal("1.250")),
            ("0002", date(2026, 1, 3), datetime(2026, 1, 3, 3, 4, 5), Decimal("-0.005")),
            ("0003", date(2026, 1, 4), datetime(2026, 1, 4, 6, 7), Decimal("1234.000")),
            ("0004", date(2024, 2, 29), datetime(2024, 2, 29, 23, 59, 58), Decimal("0.100")),
            ("0005", date(2026, 1, 5), datetime(2026, 1, 5, 9, 10), Decimal("1.250")),
            ("0006", date(2026, 1, 6), datetime(2026, 1, 6, 11, 12, 13), Decimal("-0.005")),
            ("0007", date(2026, 1, 7), datetime(2026, 1, 7, 14, 15), Decimal("1234.000")),
            ("0008", date(2026, 1, 8), datetime(2026, 1, 8, 16, 17, 18), Decimal("0.100")),
        ],
        case=1,
        as_text=False,
    )


@pytest.mark.req("06:C-30")
@pytest.mark.parametrize(
    "last_date,case",
    [
        pytest.param("2026-01/04", 2, id="hyphen-slash"),
        pytest.param("2026/01-04", 3, id="slash-hyphen"),
        pytest.param("2026-01月04", 4, id="hyphen-chinese-month"),
        pytest.param("2026/01月04", 5, id="slash-chinese-month"),
        pytest.param("2026年1-4", 6, id="chinese-year-hyphen"),
        pytest.param("2026年1/4", 7, id="chinese-year-slash"),
        pytest.param("2026-01-04日", 8, id="hyphen-day-suffix"),
        pytest.param("2026/01/04日", 9, id="slash-day-suffix"),
        pytest.param("2026年1月4", 10, id="chinese-missing-day-suffix"),
        pytest.param("2026-02-29", 11, id="invalid-calendar-day"),
    ],
)
def test_csv_non_date_cell_keeps_all_date_and_timestamp_text(
    date_forms_root: Path, last_date: str, case: int
) -> None:
    # A final ordinary code string makes both complete columns VARCHAR.
    records = [
        ("0001", "2026-01-02", "2026-01-02 01:02", "1.250"),
        ("0002", "2026/01/03", "2026/01/03 03:04:05", "-0.005"),
        ("0003", last_date, last_date + " 05:06:07", "1234"),
    ]
    _exercise(
        date_forms_root,
        records,
        [(code, day, instant, Decimal(amount)) for code, day, instant, amount in records],
        case=case,
        as_text=True,
    )


@pytest.mark.req("06:C-30")
def test_csv_final_mixed_separator_after_256_rows_preserves_entire_columns(
    date_forms_root: Path,
) -> None:
    days = ("2026-01-02", "2026/01/03", "2026年1月4日")
    amounts = ("1.250", "-0.005", "1234")
    records = [
        (
            f"{ordinal:04d}",
            days[(ordinal - 1) % 3],
            days[(ordinal - 1) % 3] + " 01:02",
            amounts[(ordinal - 1) % 3],
        )
        for ordinal in range(1, 257)
    ]
    records.append(("0257", "2026-01/04", "2026-01/04 05:06:07", "1.250"))
    assert len(records) == 257
    _exercise(
        date_forms_root,
        records,
        [(code, day, instant, Decimal(amount)) for code, day, instant, amount in records],
        case=12,
        as_text=True,
    )
