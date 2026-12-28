"""Normal same-upload CSV reparse through the unmodified native preview worker.

These tests use only tiny synthetic uploads and the real locked worker factory.
CSV decoding and inference are Python operations; they do not prove DuckDB
read_csv, queue execution, dataset registration, or deployment mount isolation.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any
from uuid import UUID

import duckdb
import pytest

from datafoundation.connect.files import task
from datafoundation.connect.files.routes import ReparseBody
from datafoundation.connect.files.service import UploadOptions

TENANT = UUID(int=200)
VERSION = UUID(int=201)
DATA = "code;day\n001;2026年12月24日\n002;2026年12月25日\n".encode()
DIGEST = hashlib.sha256(DATA).hexdigest()


@pytest.fixture
def preview_root(tmp_path: Path) -> Path:
    root = tmp_path.resolve()
    for relative in (
        f"incoming/{TENANT}",
        f"files/{TENANT}",
        f"tmp/worker/{TENANT}",
        "extensions",
    ):
        (root / relative).mkdir(parents=True)
    assert duckdb.__version__ == "2.0.1"
    assert 0 < len(DATA) <= 256
    (root / "incoming" / str(TENANT) / f"{VERSION}.upload").write_bytes(DATA)
    return root


def _options(encoding: str, delimiter: str) -> UploadOptions:
    # The actual six-field reparse request boundary, including format:null.
    body = ReparseBody.model_validate(
        {
            "options": {
                "encoding": encoding,
                "delimiter": delimiter,
                "skip_rows": 0,
                "header": True,
                "format": None,
                "sheets": [],
            }
        }
    )
    options = body.options.options()
    assert options.json() == {
        "encoding": encoding,
        "delimiter": delimiter,
        "skip_rows": 0,
        "header": True,
        "format_hint": None,
        "sheets": [],
    }
    return options


def _preview_once(
    root: Path, job: UUID, options: UploadOptions
) -> tuple[str, str, float | None, list[dict[str, Any]]]:
    original = root / "incoming" / str(TENANT) / f"{VERSION}.upload"
    worker_parent = root / "tmp" / "worker" / str(TENANT)
    files = root / "files" / str(TENANT)
    extensions = root / "extensions"
    spill = worker_parent / str(job)
    original_options = options.json()
    assert original.read_bytes() == DATA
    assert original.stat().st_size == len(DATA)
    assert hashlib.sha256(original.read_bytes()).hexdigest() == DIGEST
    assert not spill.exists()
    assert list(worker_parent.iterdir()) == []
    assert list(files.iterdir()) == []
    assert list(extensions.iterdir()) == []

    # No monkeypatch, replacement connection, or alternate factory settings:
    # _preview uses its original CSV empty preload and worker_snapshot context.
    result = task._preview(root, extensions, TENANT, VERSION, job, len(DATA), DIGEST, options)

    assert original.read_bytes() == DATA
    assert original.stat().st_size == len(DATA)
    assert hashlib.sha256(original.read_bytes()).hexdigest() == DIGEST
    assert options.json() == original_options
    assert list(original.parent.iterdir()) == [original]
    assert not spill.exists()
    assert list(worker_parent.iterdir()) == []
    assert list(files.iterdir()) == []
    assert list(extensions.iterdir()) == []
    assert not list(root.rglob("*.parquet"))
    return result


def _sheet(*columns: tuple[str, str]) -> dict[str, Any]:
    return {
        "name": "CSV",
        "hidden": False,
        "selected": True,
        "rows": 2,
        "cols": len(columns),
        "columns": [{"name": name, "type": kind, "logical_type": kind} for name, kind in columns],
    }


@pytest.mark.req("06:C-30")
def test_native_csv_preview_reparse_changes_only_encoding(preview_root: Path) -> None:
    before_options = _options("latin-1", ";")
    after_options = _options("utf-8", ";")
    before_fields = before_options.json()
    after_fields = after_options.json()
    assert before_fields.pop("encoding") == "latin-1"
    assert after_fields.pop("encoding") == "utf-8"
    assert before_fields == after_fields

    before = _preview_once(preview_root, UUID(int=202), before_options)
    after = _preview_once(preview_root, UUID(int=203), after_options)

    assert before[:3] == ("csv", "latin-1", None)
    assert after[:3] == ("csv", "utf-8", None)
    assert before[3] == [_sheet(("code", "string"), ("day", "string"))]
    assert after[3] == [_sheet(("code", "string"), ("day", "date"))]


@pytest.mark.req("06:C-30")
def test_native_csv_preview_reparse_changes_only_delimiter(preview_root: Path) -> None:
    before_options = _options("utf-8", ",")
    after_options = _options("utf-8", ";")
    before_fields = before_options.json()
    after_fields = after_options.json()
    assert before_fields.pop("delimiter") == ","
    assert after_fields.pop("delimiter") == ";"
    assert before_fields == after_fields

    before = _preview_once(preview_root, UUID(int=204), before_options)
    after = _preview_once(preview_root, UUID(int=205), after_options)

    assert before[:3] == after[:3] == ("csv", "utf-8", None)
    assert before[3] == [_sheet(("code_day", "string"))]
    assert after[3] == [_sheet(("code", "string"), ("day", "date"))]
