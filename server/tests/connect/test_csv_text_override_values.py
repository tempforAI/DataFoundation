"""Owned CSV first landing through the real worker and locked snapshot factory.

Only the original recording metadata transaction is used. Real Parquet values
are checked with fixed columns and one bound owned path, not a database service.
"""

from __future__ import annotations

import hashlib
import json
import stat
from collections.abc import Callable, Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import duckdb
import pytest

from datafoundation.connect.files import snapshot, task
from datafoundation.connect.files.preflight import MAX_CELL
from datafoundation.connect.files.service import UploadOptions
from datafoundation.engine.factory import SnapshotSpec, open_locked_snapshot
from datafoundation.jobs.errors import JobFailed
from tests.connect.test_file_task_unit import (
    SOURCE,
    TENANT,
    RecordingTx,
    ctx,
    handler,
)

_OPTIONS = UploadOptions(encoding="utf-8", delimiter=",")
_DATES = ("day,amount,note\n2026/01/02,1.250,first\n2026年1月3日,-0.005,second\n,1234,\n").encode()


def _identity(path: Path) -> tuple[int, int, int, int, int]:
    value = path.stat()
    return value.st_dev, value.st_ino, value.st_mode, value.st_size, value.st_mtime_ns


def _environment(tmp_path: Path, version: UUID, data: bytes) -> tuple[Path, Path, Path]:
    root = tmp_path.resolve()
    for relative in (
        f"incoming/{TENANT}",
        f"files/{TENANT}",
        f"tmp/worker/{TENANT}",
        "extensions",
    ):
        (root / relative).mkdir(parents=True)
    original = root / "incoming" / str(TENANT) / f"{version}.upload"
    with original.open("xb") as stream:
        assert stream.write(data) == len(data)
    destination = root / "files" / str(TENANT) / str(SOURCE) / str(version) / "selected.parquet"
    assert not destination.parent.exists()
    return root, original, destination


class ValueTx(RecordingTx):
    def __init__(self, version: UUID, data: bytes) -> None:
        super().__init__()
        self.version = version
        assert self.row is not None
        self.row.update(
            status="ready",
            size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            options=json.dumps(_OPTIONS.json()),
        )

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        row = await super().fetchrow(sql, *args)
        if "SELECT f.id FROM" in sql and row is not None:
            assert args[0] == self.version
            return {"id": self.version}
        return row


@pytest.fixture
def allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def load(tx: RecordingTx, *args: Any) -> Any:
        return SimpleNamespace(principal=object(), grants=[])

    monkeypatch.setattr(task, "load_snapshot_tx", load)
    monkeypatch.setattr(task, "decide_resource", lambda *args: True)


def _preview(root: Path, version: UUID, data: bytes) -> list[dict[str, Any]]:
    info = task._preview(
        root,
        root / "extensions",
        TENANT,
        version,
        uuid4(),
        len(data),
        hashlib.sha256(data).hexdigest(),
        _OPTIONS,
    )
    assert info[:3] == ("csv", "utf-8", None)
    return info[3]


def _registered(tx: RecordingTx) -> list[tuple[Any, ...]]:
    return [
        (args[0], *args[2:]) for sql, args in tx.calls if "INSERT INTO df.dataset_columns" in sql
    ]


def _preserved(
    root: Path,
    original: Path,
    destination: Path,
    data: bytes,
    identity: tuple[int, int, int, int, int],
) -> None:
    assert original.read_bytes() == data
    assert hashlib.sha256(original.read_bytes()).hexdigest() == hashlib.sha256(data).hexdigest()
    assert _identity(original) == identity
    assert list(original.parent.iterdir()) == [original]
    assert list((root / "tmp" / "worker" / str(TENANT)).iterdir()) == []
    assert list((root / "extensions").iterdir()) == []
    assert list((root / "files" / str(TENANT)).rglob("*.parquet")) == [destination]
    assert destination.read_bytes()[:4] == b"PAR1"
    assert stat.S_IMODE(destination.stat().st_mode) == 0o400


@pytest.mark.parametrize("corrected", (False, True), ids=("default-date", "explicit-text"))
@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_worker_first_landing_text_keeps_original_date_spelling_and_decimal(
    tmp_path: Path, allowed: None, corrected: bool
) -> None:
    assert duckdb.__version__ == "2.0.1" and len(_DATES) <= 256
    version = UUID(int=901 if corrected else 902)
    root, original, destination = _environment(tmp_path, version, _DATES)
    identity = _identity(original)
    sheets = _preview(root, version, _DATES)
    assert sheets[0]["columns"] == [
        {"name": "day", "type": "date", "logical_type": "date"},
        {"name": "amount", "type": "decimal", "logical_type": "decimal(7,3)"},
        {"name": "note", "type": "string", "logical_type": "string"},
    ]
    selection: dict[str, Any] = {"name": "selected", "sheet": None}
    if corrected:
        selection["text_override"] = {"ordinal": 1, "name": "day", "logical_type": "date"}
    tx = ValueTx(version, _DATES)
    result = await handler(root)(ctx(tx, "land", target=version, extra={"selections": [selection]}))
    assert result == {"dataset_count": 1, "row_count": 3}
    connection = open_locked_snapshot(SnapshotSpec(root, root / "extensions", TENANT))
    try:
        rows = connection.execute(
            "SELECT day,amount,note,typeof(day),typeof(amount),typeof(note) "
            "FROM read_parquet(?) ORDER BY amount",
            [str(destination)],
        ).fetchall()
    finally:
        connection.close()
    engine = "VARCHAR" if corrected else "DATE"
    assert rows == [
        (
            "2026年1月3日" if corrected else date(2026, 1, 3),
            Decimal("-0.005"),
            "second",
            engine,
            "DECIMAL(7,3)",
            "VARCHAR",
        ),
        (
            "2026/01/02" if corrected else date(2026, 1, 2),
            Decimal("1.250"),
            "first",
            engine,
            "DECIMAL(7,3)",
            "VARCHAR",
        ),
        (None, Decimal("1234.000"), None, engine, "DECIMAL(7,3)", "VARCHAR"),
    ]
    assert _registered(tx) == [
        (TENANT, 1, "day", "string" if corrected else "date", engine, "day"),
        (TENANT, 2, "amount", "decimal(7,3)", "DECIMAL(7,3)", "amount"),
        (TENANT, 3, "note", "string", "VARCHAR", "note"),
    ]
    _preserved(root, original, destination, _DATES, identity)


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_text_correction_retains_original_cell_limit_and_null(
    tmp_path: Path, allowed: None
) -> None:
    assert MAX_CELL == 32767
    version = UUID(int=903)
    data = ("text_value,amount\n" + "x" * (MAX_CELL + 9) + ",1.250\n,2.500\n").encode()
    assert len(data) <= MAX_CELL + 256
    root, original, destination = _environment(tmp_path, version, data)
    identity = _identity(original)
    sheets = _preview(root, version, data)
    assert sheets[0]["truncated_cells"] == 1
    assert sheets[0]["columns"] == [
        {"name": "text_value", "type": "string", "logical_type": "string"},
        {"name": "amount", "type": "decimal", "logical_type": "decimal(4,3)"},
    ]
    tx = ValueTx(version, data)
    selection = {
        "name": "selected",
        "sheet": None,
        "text_override": {"ordinal": 1, "name": "text_value", "logical_type": "string"},
    }
    assert await handler(root)(
        ctx(tx, "land", target=version, extra={"selections": [selection]})
    ) == {"dataset_count": 1, "row_count": 2}
    connection = open_locked_snapshot(SnapshotSpec(root, root / "extensions", TENANT))
    try:
        rows = connection.execute(
            "SELECT text_value,amount,typeof(text_value),typeof(amount) "
            "FROM read_parquet(?) ORDER BY amount",
            [str(destination)],
        ).fetchall()
    finally:
        connection.close()
    assert rows == [
        ("x" * MAX_CELL, Decimal("1.250"), "VARCHAR", "DECIMAL(4,3)"),
        (None, Decimal("2.500"), "VARCHAR", "DECIMAL(4,3)"),
    ]
    assert _registered(tx) == [
        (TENANT, 1, "text_value", "string", "VARCHAR", "text_value"),
        (TENANT, 2, "amount", "decimal(4,3)", "DECIMAL(4,3)", "amount"),
    ]
    _preserved(root, original, destination, data, identity)


@pytest.mark.parametrize(
    "descriptor",
    (
        {"ordinal": 2, "name": "day", "logical_type": "date"},
        {"ordinal": 1, "name": "different_day", "logical_type": "date"},
        {"ordinal": 1, "name": "day", "logical_type": "timestamp"},
    ),
    ids=("ordinal-changed", "name-changed", "inferred-type-changed"),
)
@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_worker_declines_changed_column_descriptor_before_publishing(
    tmp_path: Path,
    allowed: None,
    descriptor: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    version = UUID(int=904)
    root, original, destination = _environment(tmp_path, version, _DATES)
    identity = _identity(original)
    _preview(root, version, _DATES)
    observed: list[tuple[tuple[str, str], ...]] = []
    original_prepare = snapshot._prepare_columns

    def observe(
        rows: Callable[[], Iterator[list[str]]], *, skip_rows: int, header: bool
    ) -> tuple[tuple[snapshot._Column, ...], int]:
        columns, count = original_prepare(rows, skip_rows=skip_rows, header=header)
        observed.append(tuple((column.name, column.logical_type) for column in columns))
        return columns, count

    # Observe the original inference without changing its inputs, work or output.
    monkeypatch.setattr(snapshot, "_prepare_columns", observe)
    tx = ValueTx(version, _DATES)
    selection = {"name": "selected", "sheet": None, "text_override": descriptor}
    with pytest.raises(JobFailed, match="file_parse_failed"):
        await handler(root)(ctx(tx, "land", target=version, extra={"selections": [selection]}))
    assert observed == [(("day", "date"), ("amount", "decimal(7,3)"), ("note", "string"))]
    assert not destination.exists() and _registered(tx) == []
    assert list((root / "files" / str(TENANT)).rglob("*.parquet")) == []
    assert list((root / "tmp" / "worker" / str(TENANT)).iterdir()) == []
    assert original.read_bytes() == _DATES and _identity(original) == identity
