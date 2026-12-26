from __future__ import annotations

import hashlib
import os
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import duckdb
import pytest

from datafoundation.connect.files import snapshot
from datafoundation.connect.files.preflight import FileFailure
from datafoundation.connect.files.snapshot import Selection, land_confirmed
from datafoundation.engine.factory import SnapshotSpec
from datafoundation.engine.worker import worker_snapshot


@pytest.mark.security
@pytest.mark.req("06:C-28")
def test_column_normalization_casts_and_prepare_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    used: set[str] = set()
    assert snapshot._name("中文", 1, used).startswith("f_")
    assert snapshot._name("1", 2, used) == "f_1"
    assert snapshot._name("1", 3, used) == "f_1_2"
    assert snapshot._cast("", "string") is None
    assert snapshot._cast("2", "integer") == 2
    assert snapshot._cast("1e2", "float") == 100.0
    assert snapshot._cast("2026年12月24日", "date") == date(2026, 12, 24)
    assert snapshot._cast("2026-12-24 12:30:01", "timestamp") == datetime(2026, 12, 24, 12, 30, 1)
    with pytest.raises(FileFailure):
        snapshot._sql_ident('bad"')
    names, kinds, count = snapshot._prepare(
        lambda: iter([["skip"], [], ["1", "1.2"]]), skip_rows=1, header=False
    )
    assert (names, kinds, count) == (["col_1", "col_2"], ["integer", "decimal"], 1)
    assert list(
        snapshot._data_rows(lambda: iter([["skip"], [], ["1"]]), skip_rows=1, header=False)
    ) == [["1"]]
    monkeypatch.setattr(snapshot, "MAX_COLUMNS", 1)
    with pytest.raises(FileFailure, match="file_limits_exceeded"):
        snapshot._prepare(lambda: iter([["a", "b"]]), skip_rows=0, header=True)
    with pytest.raises(FileFailure, match="file_parse_failed"):
        snapshot._prepare(lambda: iter([["a"], ["1", "2"]]), skip_rows=0, header=True)
    with pytest.raises(FileFailure, match="file_parse_failed"):
        snapshot._prepare(lambda: iter([]), skip_rows=0, header=True)
    monkeypatch.setattr(snapshot, "MAX_ROWS", 1)
    with pytest.raises(FileFailure, match="file_limits_exceeded"):
        snapshot._prepare(lambda: iter([["a"], ["1"], ["2"]]), skip_rows=0, header=True)


class Rows:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = iter(rows)

    def execute(self, sql: str, args: list[str]) -> Rows:
        assert "read_xlsx" in sql and args[1] == "Data"
        return self

    def fetchone(self) -> Any:
        return next(self.rows, None)


@pytest.mark.security
@pytest.mark.req("06:C-29")
def test_excel_recorded_cursor_bounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert list(
        snapshot._excel_rows(cast(duckdb.DuckDBPyConnection, Rows([(1, None)])), tmp_path, "Data")
    ) == [["1", ""]]
    with pytest.raises(FileFailure, match="file_parse_failed"):
        list(
            snapshot._excel_rows(
                cast(duckdb.DuckDBPyConnection, Rows([("x\x00y",)])), tmp_path, "Data"
            )
        )
    monkeypatch.setattr(snapshot, "MAX_COLUMNS", 1)
    with pytest.raises(FileFailure, match="file_limits_exceeded"):
        list(
            snapshot._excel_rows(cast(duckdb.DuckDBPyConnection, Rows([(1, 2)])), tmp_path, "Data")
        )


@pytest.fixture
def setup(tmp_path: Path) -> tuple[SnapshotSpec, UUID, UUID, Path]:
    tenant, source, version = uuid4(), uuid4(), uuid4()
    root = tmp_path.resolve()
    for rel in (f"incoming/{tenant}", f"files/{tenant}", f"tmp/worker/{tenant}", "extensions"):
        (root / rel).mkdir(parents=True)
    spec = SnapshotSpec(root, root / "extensions", tenant, role="worker", job_id=uuid4())
    return spec, source, version, root / "incoming" / str(tenant) / f"{version}.upload"


@pytest.mark.security
@pytest.mark.req("06:C-30")
def test_land_validation_and_quota(setup: tuple[SnapshotSpec, UUID, UUID, Path]) -> None:
    spec, source, version, raw = setup
    raw.write_bytes(b"a\n1\n")
    data = raw.read_bytes()
    good: dict[str, Any] = {
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "selections": (Selection("selected"),),
    }
    for kwargs, category in (
        ({"size": -1}, "file_parse_failed"),
        ({"max_output_bytes": 0}, "lake_quota_exceeded"),
        ({"selections": ()}, "file_limits_exceeded"),
        ({"selections": (Selection("df_forbidden"),)}, "file_parse_failed"),
        ({"selections": (Selection("selected", "Data"),)}, "file_parse_failed"),
        ({"size": 1}, "file_too_large"),
        ({"max_output_bytes": 1}, "lake_quota_exceeded"),
    ):
        with pytest.raises(FileFailure, match=category):
            land_confirmed(replace(spec, job_id=uuid4()), source, version, **{**good, **kwargs})
    with pytest.raises(FileFailure):
        snapshot._directory(Path("relative"))
    raw.unlink()
    os.mkfifo(raw)
    with pytest.raises(FileFailure, match="file_parse_failed"):
        snapshot._open_upload(raw)
    raw.unlink()
    raw.write_bytes(data)
    assert land_confirmed(spec, source, version, **good)
    with pytest.raises(FileFailure, match="file_parse_failed"):
        land_confirmed(replace(spec, job_id=uuid4()), source, version, **good)


@pytest.mark.req("06:C-30")
def test_xlsx_selection_recorded_rows_real_parquet_and_batches(
    setup: tuple[SnapshotSpec, UUID, UUID, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    spec, source, version, raw = setup
    xml = (
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheets><sheet name="Data"/></sheets></workbook>'
    )
    with zipfile.ZipFile(raw, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("xl/workbook.xml", xml)
    data = raw.read_bytes()

    @contextmanager
    def factory(s: SnapshotSpec) -> Iterator[duckdb.DuckDBPyConnection]:
        # Nonlive branch test substitutes only the uninstalled Excel binary;
        # actual worker DuckDB and Parquet remain the locked implementation.
        with worker_snapshot(replace(s, preload=())) as con:
            yield con

    def rows(con: duckdb.DuckDBPyConnection, path: Path, sheet: str) -> Iterator[list[str]]:
        assert sheet == "Data" and path.is_file()
        yield ["a", "b"]
        for i in range(300):
            yield [str(i), "1.5"]

    monkeypatch.setattr(snapshot, "worker_snapshot", factory)
    monkeypatch.setattr(snapshot, "_excel_rows", rows)
    with pytest.raises(FileFailure):
        land_confirmed(
            replace(spec, job_id=uuid4(), preload=("excel",)),
            source,
            version,
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            selections=(Selection("x", "NoSuch"),),
        )
    result = land_confirmed(
        replace(spec, preload=("excel",)),
        source,
        version,
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        selections=(Selection("x", "Data"),),
    )
    assert result[0].rows == 300
    assert (spec.data_dir / result[0].path).read_bytes()[:4] == b"PAR1"
