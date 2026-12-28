"""Normal CSV option-to-parser contracts; only tiny, job-owned temporary files."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Literal

import pytest

from datafoundation.connect.files.preflight import csv_rows, inspect
from datafoundation.connect.files.routes import ReparseBody
from datafoundation.connect.files.service import UploadOptions
from datafoundation.connect.files.snapshot import _prepare_columns

_WIRE_KEYS = ("encoding", "delimiter", "skip_rows", "header", "format", "sheets")


def _body(
    encoding: str,
    delimiter: str,
    *,
    skip_rows: int = 0,
    header: bool = True,
    format_hint: Literal["csv"] | None = "csv",
) -> ReparseBody:
    return ReparseBody.model_validate(
        {
            "options": {
                "encoding": encoding,
                "delimiter": delimiter,
                "skip_rows": skip_rows,
                "header": header,
                "format": format_hint,
                "sheets": [],
            }
        }
    )


def _check_csv(
    path: Path,
    options: UploadOptions,
    *,
    encoding: str,
    confidence: float | None,
    rows: list[list[str]],
    columns: tuple[tuple[str, str], ...],
    count: int,
) -> None:
    original = path.read_bytes()
    assert len(original) <= 256
    info = inspect(path, encoding=options.encoding)
    assert info.format == "csv"
    assert info.encoding == encoding
    assert info.confidence == confidence
    assert info.sheets == ()
    assert list(csv_rows(path, info, delimiter=options.delimiter)) == rows

    def read_rows() -> Iterator[list[str]]:
        yield from csv_rows(path, info, delimiter=options.delimiter)

    prepared, actual_count = _prepare_columns(
        read_rows, skip_rows=options.skip_rows, header=options.header
    )
    assert tuple((column.name, column.kind) for column in prepared) == columns
    assert actual_count == count
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    ("encoding", "first", "second"),
    (
        pytest.param("utf-8", "茶", "米", id="utf-8"),
        pytest.param("utf-8-sig", "茶", "米", id="utf-8-sig"),
        pytest.param("utf-16", "茶", "米", id="utf-16"),
        pytest.param("utf-16-le", "茶", "米", id="utf-16-le"),
        pytest.param("utf-16-be", "茶", "米", id="utf-16-be"),
        pytest.param("gb18030", "茶", "米", id="gb18030"),
        pytest.param("big5", "茶", "米", id="big5"),
        pytest.param("latin-1", "café", "thé", id="latin-1"),
    ),
)
def test_explicit_encoding_preserves_six_options_and_csv_values(
    tmp_path: Path, encoding: str, first: str, second: str
) -> None:
    path = tmp_path / "explicit.csv"
    path.write_bytes(f"Product,Units\n{first},4\n{second},6\n".encode(encoding))
    body = _body(encoding, ",")
    assert body.options.model_dump(include=set(_WIRE_KEYS)) == {
        "encoding": encoding,
        "delimiter": ",",
        "skip_rows": 0,
        "header": True,
        "format": "csv",
        "sheets": [],
    }
    options = body.options.options()
    assert options.json() == {
        "encoding": encoding,
        "delimiter": ",",
        "skip_rows": 0,
        "header": True,
        "format_hint": "csv",
        "sheets": [],
    }
    _check_csv(
        path,
        options,
        encoding=encoding,
        confidence=None,
        rows=[["Product", "Units"], [first, "4"], [second, "6"]],
        columns=(("product", "string"), ("units", "integer")),
        count=2,
    )


def test_gb18030_semicolon_skip_seven_without_header(tmp_path: Path) -> None:
    path = tmp_path / "gb18030.csv"
    path.write_bytes(("note\n" * 7 + "青;7\n蓝;9\n").encode("gb18030"))
    body = _body("gb18030", ";", skip_rows=7, header=False, format_hint=None)
    options = body.options.options()
    assert options.json() == {
        "encoding": "gb18030",
        "delimiter": ";",
        "skip_rows": 7,
        "header": False,
        "format_hint": None,
        "sheets": [],
    }
    assert body.options.model_dump(include=set(_WIRE_KEYS)) == {
        "encoding": "gb18030",
        "delimiter": ";",
        "skip_rows": 7,
        "header": False,
        "format": None,
        "sheets": [],
    }
    _check_csv(
        path,
        options,
        encoding="gb18030",
        confidence=None,
        rows=[["note"]] * 7 + [["青", "7"], ["蓝", "9"]],
        columns=(("col_1", "string"), ("col_2", "integer")),
        count=2,
    )


def test_utf8_tab_header_and_skip_preserve_null_format(tmp_path: Path) -> None:
    path = tmp_path / "tab.csv"
    path.write_bytes("metadata\nproductName\tUnits\n甲\t4\n乙\t6\n".encode("utf-8"))
    body = _body("utf-8", "\t", skip_rows=1, format_hint=None)
    options = body.options.options()
    assert options.json() == {
        "encoding": "utf-8",
        "delimiter": "\t",
        "skip_rows": 1,
        "header": True,
        "format_hint": None,
        "sheets": [],
    }
    assert body.options.model_dump(include=set(_WIRE_KEYS)) == {
        "encoding": "utf-8",
        "delimiter": "\t",
        "skip_rows": 1,
        "header": True,
        "format": None,
        "sheets": [],
    }
    _check_csv(
        path,
        options,
        encoding="utf-8",
        confidence=None,
        rows=[["metadata"], ["productName", "Units"], ["甲", "4"], ["乙", "6"]],
        columns=(("product_name", "string"), ("units", "integer")),
        count=2,
    )


def test_auto_encoding_delimiter_and_null_format_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "auto.csv"
    path.write_bytes("product,units\n甲,4\n乙,6\n".encode("utf-8-sig"))
    body = _body("auto", "auto", format_hint=None)
    options = body.options.options()
    stored = options.json()
    assert stored == {
        "encoding": None,
        "delimiter": "auto",
        "skip_rows": 0,
        "header": True,
        "format_hint": None,
        "sheets": [],
    }
    restored = ReparseBody.model_validate(
        {
            "options": {
                "encoding": "auto" if stored["encoding"] is None else stored["encoding"],
                "delimiter": stored["delimiter"],
                "skip_rows": stored["skip_rows"],
                "header": stored["header"],
                "format": stored["format_hint"],
                "sheets": stored["sheets"],
            }
        }
    )
    assert restored.options.model_dump(include=set(_WIRE_KEYS)) == {
        "encoding": "auto",
        "delimiter": "auto",
        "skip_rows": 0,
        "header": True,
        "format": None,
        "sheets": [],
    }
    assert restored.options.options() == options
    _check_csv(
        path,
        restored.options.options(),
        encoding="utf-8-sig",
        confidence=1.0,
        rows=[["product", "units"], ["甲", "4"], ["乙", "6"]],
        columns=(("product", "string"), ("units", "integer")),
        count=2,
    )
    # Detection is a result, not permission to replace the stored choice.
    assert options.json() == stored
    assert body.options.encoding == "auto"
    assert body.options.format is None


def test_changing_only_delimiter_changes_columns_not_other_options(tmp_path: Path) -> None:
    path = tmp_path / "changed.csv"
    path.write_bytes(b"metadata\nproduct;units\npear;4\nplum;6\n")
    before = _body("utf-8", ",", skip_rows=1, format_hint=None)
    stored = before.options.options().json()
    after = _body("utf-8", ";", skip_rows=1, format_hint=None)
    assert after.options.options().json() == {**stored, "delimiter": ";"}
    assert before.options.options().json() == stored
    assert before.options.model_dump(include=set(_WIRE_KEYS)) == {
        "encoding": "utf-8",
        "delimiter": ",",
        "skip_rows": 1,
        "header": True,
        "format": None,
        "sheets": [],
    }
    assert after.options.model_dump(include=set(_WIRE_KEYS)) == {
        "encoding": "utf-8",
        "delimiter": ";",
        "skip_rows": 1,
        "header": True,
        "format": None,
        "sheets": [],
    }
    _check_csv(
        path,
        before.options.options(),
        encoding="utf-8",
        confidence=None,
        rows=[["metadata"], ["product;units"], ["pear;4"], ["plum;6"]],
        columns=(("product_units", "string"),),
        count=2,
    )
    _check_csv(
        path,
        after.options.options(),
        encoding="utf-8",
        confidence=None,
        rows=[["metadata"], ["product", "units"], ["pear", "4"], ["plum", "6"]],
        columns=(("product", "string"), ("units", "integer")),
        count=2,
    )
