"""Owned CSV first landing preserves supported original column labels.

The real preview and worker write one new locked Parquet snapshot. Metadata
registration uses only a recording transaction; this is not PostgreSQL proof.
"""

from __future__ import annotations

import hashlib
import json
import stat
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import duckdb
import pytest

from datafoundation.connect.files import task
from datafoundation.connect.files.service import UploadOptions
from datafoundation.engine.factory import SnapshotSpec, open_locked_snapshot
from tests.connect.test_file_task_unit import (
    SOURCE,
    TENANT,
    RecordingTx,
    ctx,
    handler,
)

_DATASET = UUID(int=4701)
_INSERT = (
    "INSERT INTO df.dataset_columns(tenant_id,dataset_id,ordinal,name,"
    "logical_type,engine_type,sensitivity_pending,label)"
    "VALUES($1,$2,$3,$4,$5,$6,true,$7)"
)


@dataclass(frozen=True)
class Observation:
    preview: list[dict[str, Any]]
    registered: list[tuple[Any, ...]]
    physical: list[tuple[str, str]]
    rows: list[tuple[Any, ...]]


class LabelTx(RecordingTx):
    def __init__(self, version: UUID, data: bytes, options: UploadOptions) -> None:
        super().__init__()
        self.version = version
        assert self.quota is not None
        self.quota["file_bytes_used"] = len(data)
        assert self.row is not None
        self.row.update(
            status="ready",
            size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            options=json.dumps(options.json()),
        )

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        value = await super().fetchrow(sql, *args)
        if "SELECT f.id FROM" in sql and value is not None:
            assert args[0] == self.version
            return {"id": self.version}
        return value

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "INSERT INTO df.datasets" in sql:
            self.calls.append((sql, args))
            return _DATASET
        return await super().fetchval(sql, *args)


@pytest.fixture
def recorded_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    async def load(tx: RecordingTx, *args: Any) -> Any:
        return SimpleNamespace(principal=object(), grants=[])

    monkeypatch.setattr(task, "load_snapshot_tx", load)
    monkeypatch.setattr(task, "decide_resource", lambda *args: True)


def _identity(path: Path) -> tuple[int, int, int, int, int]:
    value = path.stat()
    return value.st_dev, value.st_ino, value.st_mode, value.st_size, value.st_mtime_ns


def _hashed_name(value: str) -> str:
    # Independent documented non-secret naming digest, not the product helper.
    return "f_" + hashlib.sha1(value.encode(), usedforsecurity=False).hexdigest()[:8]


def _column(name: str, kind: str, logical_type: str | None = None) -> dict[str, str]:
    return {"name": name, "type": kind, "logical_type": logical_type or kind}


async def _exercise(
    tmp_path: Path,
    data: bytes,
    *,
    options: UploadOptions,
    version: UUID,
    override: dict[str, Any] | None = None,
) -> Observation:
    assert duckdb.__version__ == "2.0.1" and len(data) <= 2048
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
    identity = _identity(original)
    digest = hashlib.sha256(data).hexdigest()
    info = task._preview(
        root,
        root / "extensions",
        TENANT,
        version,
        uuid4(),
        len(data),
        digest,
        options,
    )
    assert info[:3] == ("csv", "utf-8", None)
    assert len(info[3]) == 1
    assert all(set(column) == {"name", "type", "logical_type"} for column in info[3][0]["columns"])
    assert list((root / "files" / str(TENANT)).rglob("*.parquet")) == []
    selection: dict[str, Any] = {"name": "selected", "sheet": None}
    if override is not None:
        selection["text_override"] = override
    tx = LabelTx(version, data, options)
    result = await handler(root)(ctx(tx, "land", target=version, extra={"selections": [selection]}))
    assert result == {"dataset_count": 1, "row_count": info[3][0]["rows"]}
    entries = [(sql, args) for sql, args in tx.calls if "INSERT INTO df.dataset_columns" in sql]
    assert len(entries) == info[3][0]["cols"]
    registered = [(args[0], *args[2:]) for _, args in entries]
    destination = root / "files" / str(TENANT) / str(SOURCE) / str(version) / "selected.parquet"
    connection = open_locked_snapshot(SnapshotSpec(root, root / "extensions", TENANT))
    try:
        cursor = connection.execute(
            "SELECT * FROM read_parquet(?) ORDER BY 1 NULLS LAST", [str(destination)]
        )
        physical = [(column[0], str(column[1])) for column in cursor.description or []]
        rows = cursor.fetchall()
    finally:
        connection.close()
    assert original.read_bytes() == data
    assert hashlib.sha256(original.read_bytes()).hexdigest() == digest
    assert _identity(original) == identity
    assert list(original.parent.iterdir()) == [original]
    assert list((root / "tmp" / "worker" / str(TENANT)).iterdir()) == []
    assert list((root / "extensions").iterdir()) == []
    assert list((root / "files" / str(TENANT)).rglob("*.parquet")) == [destination]
    assert destination.read_bytes()[:4] == b"PAR1"
    assert stat.S_IMODE(destination.stat().st_mode) == 0o400
    assert not any(path.name.startswith(".land-") for path in destination.parent.parent.iterdir())
    for sql, args in entries:
        assert "".join(sql.split()) == "".join(_INSERT.split())
        assert len(args) == 7 and args[:2] == (TENANT, _DATASET)
    assert not any(
        "label" in sql for sql, _ in tx.calls if "INSERT INTO df.dataset_columns" not in sql
    )
    return Observation(info[3], registered, physical, rows)


def _options(*, skip_rows: int = 0, header: bool = True) -> UploadOptions:
    return UploadOptions(
        encoding="utf-8",
        delimiter=",",
        skip_rows=skip_rows,
        header=header,
        format_hint="csv",
        sheets=(),
    )


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_csv_landing_labels_keep_original_chinese_and_camel_case_after_skip(
    tmp_path: Path, recorded_policy: None
) -> None:
    data = (
        "演示说明\n\nCustomerCode,客户名称,OrderDate,amount\n"
        "001,茶,2026/01/02,1.250\n002,米,2026年1月3日,-0.005\n003,豆,2026-01-04,1234\n"
    ).encode()
    observed = await _exercise(
        tmp_path, data, options=_options(skip_rows=1), version=UUID(int=4711)
    )
    chinese = _hashed_name("客户名称")
    assert observed.preview == [
        {
            "name": "CSV",
            "hidden": False,
            "selected": True,
            "rows": 3,
            "cols": 4,
            "columns": [
                _column("customer_code", "string"),
                _column(chinese, "string"),
                _column("order_date", "date"),
                _column("amount", "decimal", "decimal(7,3)"),
            ],
        }
    ]
    assert observed.registered == [
        (TENANT, 1, "customer_code", "string", "VARCHAR", "CustomerCode"),
        (TENANT, 2, chinese, "string", "VARCHAR", "客户名称"),
        (TENANT, 3, "order_date", "date", "DATE", "OrderDate"),
        (TENANT, 4, "amount", "decimal(7,3)", "DECIMAL(7,3)", "amount"),
    ]
    assert observed.physical == [
        ("customer_code", "VARCHAR"),
        (chinese, "VARCHAR"),
        ("order_date", "DATE"),
        ("amount", "DECIMAL(7,3)"),
    ]
    assert observed.rows == [
        ("001", "茶", date(2026, 1, 2), Decimal("1.250")),
        ("002", "米", date(2026, 1, 3), Decimal("-0.005")),
        ("003", "豆", date(2026, 1, 4), Decimal("1234.000")),
    ]


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_csv_landing_labels_decline_duplicate_and_normalized_collisions(
    tmp_path: Path, recorded_policy: None
) -> None:
    data = b"dup,dup,OrderID,order_id,goodLabel\n001,002,003,004,kept\n005,006,007,008,still\n"
    observed = await _exercise(tmp_path, data, options=_options(), version=UUID(int=4712))
    names = ("dup", "dup_2", "order_id", "order_id_2", "good_label")
    assert observed.preview[0] == {
        "name": "CSV",
        "hidden": False,
        "selected": True,
        "rows": 2,
        "cols": 5,
        "columns": [_column(name, "string") for name in names],
    }
    assert observed.registered == [
        (TENANT, 1, "dup", "string", "VARCHAR", ""),
        (TENANT, 2, "dup_2", "string", "VARCHAR", ""),
        (TENANT, 3, "order_id", "string", "VARCHAR", ""),
        (TENANT, 4, "order_id_2", "string", "VARCHAR", ""),
        (TENANT, 5, "good_label", "string", "VARCHAR", "goodLabel"),
    ]
    assert observed.physical == [(name, "VARCHAR") for name in names]
    assert observed.rows == [
        ("001", "002", "003", "004", "kept"),
        ("005", "006", "007", "008", "still"),
    ]


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_csv_without_header_keeps_first_body_row_and_empty_labels(
    tmp_path: Path, recorded_policy: None
) -> None:
    data = "001,2026/01/02,1.250\n002,2026年1月3日,-0.005\n".encode()
    observed = await _exercise(
        tmp_path, data, options=_options(header=False), version=UUID(int=4713)
    )
    assert observed.preview[0] == {
        "name": "CSV",
        "hidden": False,
        "selected": True,
        "rows": 2,
        "cols": 3,
        "columns": [
            _column("col_1", "string"),
            _column("col_2", "date"),
            _column("col_3", "decimal", "decimal(4,3)"),
        ],
    }
    assert observed.registered == [
        (TENANT, 1, "col_1", "string", "VARCHAR", ""),
        (TENANT, 2, "col_2", "date", "DATE", ""),
        (TENANT, 3, "col_3", "decimal(4,3)", "DECIMAL(4,3)", ""),
    ]
    assert observed.physical == [
        ("col_1", "VARCHAR"),
        ("col_2", "DATE"),
        ("col_3", "DECIMAL(4,3)"),
    ]
    assert observed.rows == [
        ("001", date(2026, 1, 2), Decimal("1.250")),
        ("002", date(2026, 1, 3), Decimal("-0.005")),
    ]


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_csv_landing_labels_preserve_fifty_characters_without_rewriting_others(
    tmp_path: Path, recorded_policy: None
) -> None:
    headers = [
        "文" * 50,
        "字" * 51,
        "",
        " leading",
        "trailing ",
        "control\tlabel",
        "hidden\u200blabel",
        "!!!",
        "_",
        "valid",
    ]
    data = (",".join(headers) + "\n001,002,003,004,005,006,007,008,009,010\n").encode()
    observed = await _exercise(tmp_path, data, options=_options(), version=UUID(int=4714))
    names = (
        _hashed_name(headers[0]),
        _hashed_name(headers[1]),
        "col_3",
        "leading",
        "trailing",
        "control_label",
        _hashed_name(headers[6]),
        "col_8",
        "col_9",
        "valid",
    )
    assert observed.preview[0] == {
        "name": "CSV",
        "hidden": False,
        "selected": True,
        "rows": 1,
        "cols": 10,
        "columns": [_column(name, "string") for name in names],
    }
    labels = (headers[0], "", "", "", "", "", "", "", "", "valid")
    assert len(headers[0]) == 50 and len(headers[1]) == 51
    assert observed.registered == [
        (TENANT, ordinal, name, "string", "VARCHAR", label)
        for ordinal, (name, label) in enumerate(zip(names, labels, strict=True), 1)
    ]
    assert observed.physical == [(name, "VARCHAR") for name in names]
    assert observed.rows == [
        ("001", "002", "003", "004", "005", "006", "007", "008", "009", "010"),
    ]


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_csv_text_correction_keeps_header_label_original_values_and_decimal(
    tmp_path: Path, recorded_policy: None
) -> None:
    data = (
        "EventDate,amount,note\n2026/01/02,1.250,first\n2026年1月3日,-0.005,second\n,1234,\n"
    ).encode()
    observed = await _exercise(
        tmp_path,
        data,
        options=_options(),
        version=UUID(int=4715),
        override={"ordinal": 1, "name": "event_date", "logical_type": "date"},
    )
    assert observed.preview[0] == {
        "name": "CSV",
        "hidden": False,
        "selected": True,
        "rows": 3,
        "cols": 3,
        "columns": [
            _column("event_date", "date"),
            _column("amount", "decimal", "decimal(7,3)"),
            _column("note", "string"),
        ],
    }
    assert observed.registered == [
        (TENANT, 1, "event_date", "string", "VARCHAR", "EventDate"),
        (TENANT, 2, "amount", "decimal(7,3)", "DECIMAL(7,3)", "amount"),
        (TENANT, 3, "note", "string", "VARCHAR", "note"),
    ]
    assert observed.physical == [
        ("event_date", "VARCHAR"),
        ("amount", "DECIMAL(7,3)"),
        ("note", "VARCHAR"),
    ]
    assert observed.rows == [
        ("2026/01/02", Decimal("1.250"), "first"),
        ("2026年1月3日", Decimal("-0.005"), "second"),
        (None, Decimal("1234.000"), None),
    ]
