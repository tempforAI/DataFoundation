"""Normal CSV clipping metadata through original preview and snapshot entry points.

Only owned fictional temporary uploads are used. Assertions expose lengths,
counts and short metadata, never the long cell text. No registered job, database
or external parser extension is involved.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import duckdb
import pytest

from datafoundation.connect.files.preflight import MAX_CELL, csv_rows, inspect
from datafoundation.connect.files.service import UploadOptions
from datafoundation.connect.files.snapshot import Selection, _prepare_columns, land_confirmed
from datafoundation.connect.files.task import _preview
from datafoundation.engine.factory import SnapshotSpec, open_locked_snapshot

_UPLOAD_TENANT = UUID(int=601)
_UPLOAD_VERSION = UUID(int=602)


def _identity(path: Path) -> tuple[int, int, int, int, int]:
    value = path.stat()
    return value.st_dev, value.st_ino, value.st_mode, value.st_size, value.st_mtime_ns


@dataclass(frozen=True)
class _Upload:
    root: Path
    extensions: Path
    tenant: UUID
    version: UUID
    path: Path
    size: int
    digest: str
    identity: tuple[int, int, int, int, int]

    def unchanged(self) -> None:
        assert _identity(self.path) == self.identity
        assert hashlib.sha256(self.path.read_bytes()).hexdigest() == self.digest
        assert list(self.path.parent.iterdir()) == [self.path]
        assert list((self.root / "tmp" / "worker" / str(self.tenant)).iterdir()) == []
        assert list(self.extensions.iterdir()) == []

    def preview(self, *, job: int = 603, skip_rows: int = 0, header: bool = True) -> dict[str, Any]:
        result = _preview(
            self.root,
            self.extensions,
            self.tenant,
            self.version,
            UUID(int=job),
            self.size,
            self.digest,
            UploadOptions(encoding="utf-8", delimiter=";", skip_rows=skip_rows, header=header),
        )
        assert result[:3] == ("csv", "utf-8", None)
        assert len(result[3]) == 1
        sheet = result[3][0]
        assert (sheet["name"], sheet["hidden"], sheet["selected"]) == ("CSV", False, True)
        assert len(sheet["columns"]) == sheet["cols"]
        self.unchanged()
        return sheet


def _upload(
    tmp_path: Path,
    text: str,
    *,
    tenant: UUID = _UPLOAD_TENANT,
    version: UUID = _UPLOAD_VERSION,
) -> _Upload:
    root = tmp_path.resolve()
    incoming = root / "incoming" / str(tenant)
    extensions = root / "extensions"
    for directory in (
        incoming,
        root / "files" / str(tenant),
        root / "tmp" / "worker" / str(tenant),
        extensions,
    ):
        directory.mkdir(parents=True)
    data = text.encode("utf-8")
    assert 0 < len(data) <= 512 * 1024
    path = incoming / f"{version}.upload"
    with path.open("xb") as stream:
        assert stream.write(data) == len(data)
    return _Upload(
        root,
        extensions,
        tenant,
        version,
        path,
        len(data),
        hashlib.sha256(data).hexdigest(),
        _identity(path),
    )


def _count(sheet: dict[str, Any], expected: int | None) -> None:
    if expected is None:
        assert "truncated_cells" not in sheet
    else:
        assert type(sheet.get("truncated_cells")) is int
        assert sheet["truncated_cells"] == expected


@pytest.mark.req("06:C-30")
@pytest.mark.parametrize(
    ("width", "expected"),
    [(32767, None), (32768, 1)],
    ids=["unicode-exact-limit", "unicode-one-over"],
)
def test_csv_unicode_limit_and_original_interfaces(
    tmp_path: Path, width: int, expected: int | None
) -> None:
    assert MAX_CELL == 32767
    upload = _upload(tmp_path, "item\n" + "茶" * width + "\n")
    info = inspect(upload.path, encoding="utf-8")
    for _ in range(2):
        rows = list(csv_rows(upload.path, info, delimiter=";"))
        assert [type(row) is list for row in rows] == [True, True]
        assert [[len(value) for value in row] for row in rows] == [[4], [32767]]
    prepared = _prepare_columns(
        lambda: csv_rows(upload.path, info, delimiter=";"), skip_rows=0, header=True
    )
    assert (len(prepared), len(prepared[0]), prepared[1]) == (2, 1, 1)
    assert prepared[0][0].kind == "string"
    sheet = upload.preview()
    assert (sheet["rows"], sheet["cols"]) == (1, 1)
    _count(sheet, expected)


@pytest.mark.req("06:C-30")
def test_csv_counts_cells_not_removed_characters_or_rows(tmp_path: Path) -> None:
    text = "left;right\n" + "茶" * 32768 + ";" + "米" * 32776 + "\n"
    upload = _upload(tmp_path, text)
    sheet = upload.preview()
    assert (sheet["rows"], sheet["cols"]) == (1, 2)
    _count(sheet, 2)


@pytest.mark.req("06:C-30")
def test_csv_excludes_logical_skip_and_first_nonempty_header(tmp_path: Path) -> None:
    note = '"' + "备" * 32767 + "\n注" + '"\n'
    text = note + "\n" + "列" * 32768 + ";item\n001;茶\n"
    upload = _upload(tmp_path, text)
    sheet = upload.preview(skip_rows=1)
    assert (sheet["rows"], sheet["cols"]) == (1, 2)
    _count(sheet, None)


@pytest.mark.req("06:C-30")
def test_csv_without_header_counts_first_nonempty_record(tmp_path: Path) -> None:
    upload = _upload(tmp_path, "\n" + "茶" * 32768 + "\n米\n")
    sheet = upload.preview(header=False)
    assert (sheet["rows"], sheet["cols"]) == (2, 1)
    assert [column["name"] for column in sheet["columns"]] == ["col_1"]
    _count(sheet, 1)


@pytest.mark.req("06:C-30")
def test_csv_empty_and_short_body_records_do_not_add_cells(tmp_path: Path) -> None:
    upload = _upload(tmp_path, "code;item\n001;" + "茶" * 32768 + "\n\n002\n")
    sheet = upload.preview()
    assert (sheet["rows"], sheet["cols"]) == (3, 2)
    _count(sheet, 1)


@pytest.mark.req("06:C-30")
@pytest.mark.parametrize("quote", ['"', "'"], ids=["double-quoted", "single-quoted"])
def test_csv_quoted_newline_counts_one_logical_cell(tmp_path: Path, quote: str) -> None:
    field = "茶" * 32766 + "\n米米"
    text = "code;item\n001;" + quote + field + quote + "\n002;米\n"
    upload = _upload(tmp_path, text)
    sheet = upload.preview()
    assert (sheet["rows"], sheet["cols"]) == (2, 2)
    _count(sheet, 1)


@pytest.mark.req("06:C-30")
def test_csv_repeated_preview_and_first_snapshot_keep_one_count(tmp_path: Path) -> None:
    assert duckdb.__version__ == "2.0.1"
    text = "code;item\n001;" + "茶" * 32768 + "\n002;" + "米" * 32767 + "\n\n003\n"
    upload = _upload(tmp_path, text)
    previews = [upload.preview(job=605), upload.preview(job=606)]
    source = UUID(int=604)
    destination = (
        upload.root
        / "files"
        / str(upload.tenant)
        / str(source)
        / str(upload.version)
        / "csv_clipped_lengths.parquet"
    )
    assert not destination.parent.exists()
    spec = SnapshotSpec(
        upload.root, upload.extensions, upload.tenant, role="worker", job_id=UUID(int=607)
    )
    assert spec.preload == ()
    outputs = land_confirmed(
        spec,
        source,
        upload.version,
        size=upload.size,
        sha256=upload.digest,
        selections=(Selection(name="csv_clipped_lengths"),),
        encoding="utf-8",
        delimiter=";",
        skip_rows=0,
        header=True,
    )
    assert len(outputs) == 1
    assert (outputs[0].rows, len(outputs[0].column_specs)) == (4, 2)
    assert [
        (column.name, column.logical_type, column.engine_type) for column in outputs[0].column_specs
    ] == [("code", "string", "VARCHAR"), ("item", "string", "VARCHAR")]
    assert outputs[0].path == str(destination.relative_to(upload.root))
    assert destination.is_file()
    assert list((upload.root / "files").rglob("*.parquet")) == [destination]
    upload.unchanged()

    # Existing read-only factory, fixed length/count expressions and one bound
    # first-time owned Parquet path; no cell text is returned to the test.
    connection = open_locked_snapshot(SnapshotSpec(upload.root, upload.extensions, upload.tenant))
    try:
        lengths = connection.execute(
            "SELECT count(*),count(code),count(item),"
            "min(length(item)),max(length(item)),"
            "count(*) FILTER (WHERE code IS NULL AND item IS NULL),"
            "count(*) FILTER (WHERE code='001' AND length(item)=32767),"
            "count(*) FILTER (WHERE code='002' AND length(item)=32767),"
            "count(*) FILTER (WHERE code='003' AND item IS NULL) "
            "FROM read_parquet(?)",
            [str(destination)],
        ).fetchall()
    finally:
        connection.close()
    assert lengths == [(4, 3, 2, 32767, 32767, 1, 1, 1, 1)]
    previews.append(upload.preview(job=608))
    assert [(sheet["rows"], sheet["cols"]) for sheet in previews] == [(4, 2)] * 3
    assert [sheet.get("truncated_cells") for sheet in previews] == [1, 1, 1]
    upload.unchanged()
