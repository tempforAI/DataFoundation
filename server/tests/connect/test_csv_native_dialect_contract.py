"""Normal native CSV dialect feasibility, not a product-parser acceptance.

Only job-owned tiny fixtures and the original locked worker factory are used.
read_csv must discover separators and quotes; no quote is supplied by the test.
The GB18030 case uses a test-only strict streaming conversion to UTF-8, not a
claim that the production CSV reader already performs that conversion.

Each case has its own pass/fail oracle. In particular, silent preamble/empty-row
loss is not accepted as compatibility with the existing Python row contract.
There is no pytest skipping, xfail, fallback reader, database service, extension download or network.
"""

from __future__ import annotations

import codecs
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

import duckdb
import pytest

from datafoundation.engine.factory import SnapshotSpec
from datafoundation.engine.worker import worker_snapshot

TENANT = UUID(int=341)
JOB = UUID(int=342)
QUOTED = "code;item\n001;'红茶;牛奶'\n002;'米饭'\n"
PREAMBLE = "report\ncode;item\n001;tea\n002;rice\n"


@contextmanager
def _native_csv(
    tmp_path: Path, text: str, *, encoding: str = "utf-8"
) -> Iterator[tuple[duckdb.DuckDBPyConnection, Path]]:
    """Stage exactly one known fixture; never alter native factory settings."""
    assert duckdb.__version__ == "2.0.1"
    root = tmp_path.resolve(strict=True)
    files = root / "files" / str(TENANT)
    parent = root / "tmp" / "worker" / str(TENANT)
    incoming = root / "incoming" / str(TENANT)
    extensions = root / "extensions"
    for directory in (files, parent, incoming, extensions):
        directory.mkdir(parents=True)
    original = incoming / "dialect.upload"
    raw = text.encode(encoding, errors="strict")
    assert 0 < len(raw) <= 256
    original.write_bytes(raw)
    before = original.stat()
    identity = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
    spec = SnapshotSpec(root, extensions, TENANT, role="worker", job_id=JOB)
    assert spec.preload == ()
    spill = parent / str(JOB)
    with worker_snapshot(spec) as con:
        staged = spill / ("upload.xlsx" if encoding == "utf-8" else "converted.csv")
        decoder = codecs.getincrementaldecoder(encoding)("strict")
        with original.open("rb") as reader, staged.open("xb") as writer:
            while chunk := reader.read(7):
                writer.write(decoder.decode(chunk, final=False).encode())
            writer.write(decoder.decode(b"", final=True).encode())
        assert 0 < staged.stat().st_size <= 512
        assert staged.read_bytes() == text.encode()
        yield con, staged
    assert not spill.exists()
    assert list(parent.iterdir()) == []
    assert list(files.iterdir()) == []
    assert list(extensions.iterdir()) == []
    assert list(incoming.iterdir()) == [original]
    assert original.read_bytes() == raw
    after = original.stat()
    assert (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) == identity


def _read(
    con: duckdb.DuckDBPyConnection,
    path: Path,
    *,
    skip: int,
    header: bool,
    padding: bool = False,
) -> tuple[tuple[str, ...], list[tuple[object, ...]]]:
    # Constant built-in function and options; only this test's one path is bound.
    statements = {
        (0, True, False): (
            "SELECT * FROM read_csv(?, auto_detect=true, all_varchar=true, "
            "sample_size=-1, header=true, skip=0, null_padding=false)"
        ),
        (0, False, False): (
            "SELECT * FROM read_csv(?, auto_detect=true, all_varchar=true, "
            "sample_size=-1, header=false, skip=0, null_padding=false)"
        ),
        (1, False, False): (
            "SELECT * FROM read_csv(?, auto_detect=true, all_varchar=true, "
            "sample_size=-1, header=false, skip=1, null_padding=false)"
        ),
        (0, True, True): (
            "SELECT * FROM read_csv(?, auto_detect=true, all_varchar=true, "
            "sample_size=-1, header=true, skip=0, null_padding=true)"
        ),
    }
    result = con.execute(statements[skip, header, padding], [str(path)])
    assert result.description is not None
    names = tuple(str(column[0]) for column in result.description)
    assert all(str(column[1]) == "VARCHAR" for column in result.description)
    rows: list[tuple[object, ...]] = result.fetchall()
    return names, rows


def _same_rows(actual: list[tuple[object, ...]], expected: list[tuple[object, ...]]) -> None:
    # Worker mode does not promise insertion order. Count duplicates as well as
    # every cell; neither missing rows nor extra rows can pass this comparison.
    assert len(actual) == len(expected)
    assert Counter(actual) == Counter(expected)


def test_native_csv_detects_comma_and_double_quotes(tmp_path: Path) -> None:
    text = 'code,item\n001,"tea,milk"\n002,"rice"\n'
    with _native_csv(tmp_path, text) as (con, path):
        names, rows = _read(con, path, skip=0, header=True)
        assert names == ("code", "item")
        _same_rows(rows, [("001", "tea,milk"), ("002", "rice")])


def test_native_csv_detects_semicolon_and_single_quotes(tmp_path: Path) -> None:
    with _native_csv(tmp_path, QUOTED) as (con, path):
        names, rows = _read(con, path, skip=0, header=True)
        assert names == ("code", "item")
        _same_rows(rows, [("001", "红茶;牛奶"), ("002", "米饭")])


def test_native_csv_detects_quotes_after_strict_gb18030_transcode(tmp_path: Path) -> None:
    with _native_csv(tmp_path, QUOTED, encoding="gb18030") as (con, path):
        names, rows = _read(con, path, skip=0, header=True)
        assert names == ("code", "item")
        _same_rows(rows, [("001", "红茶;牛奶"), ("002", "米饭")])


def test_native_csv_skip_zero_rejects_narrow_preamble_without_losing_it(tmp_path: Path) -> None:
    with _native_csv(tmp_path, PREAMBLE) as (con, path):
        # The existing row contract rejects this width change when skip=0.
        # A successful read that silently drops "report" must fail this case.
        # Factory/configuration/path/Binder errors are not this expected error.
        with pytest.raises(
            duckdb.InvalidInputException,
            match=r"(?:Error when sniffing file|CSV Error on Line:)",
        ):
            _read(con, path, skip=0, header=False)


def test_native_csv_skip_one_keeps_header_row_when_header_is_false(tmp_path: Path) -> None:
    with _native_csv(tmp_path, PREAMBLE) as (con, path):
        names, rows = _read(con, path, skip=1, header=False)
        assert len(names) == 2
        assert rows and rows[0] == ("code", "item")
        _same_rows(rows, [("code", "item"), ("001", "tea"), ("002", "rice")])


def test_native_csv_retains_middle_empty_row_count(tmp_path: Path) -> None:
    text = "code;item\n001;tea\n\n002;rice\n"
    with _native_csv(tmp_path, text) as (con, path):
        names, rows = _read(con, path, skip=0, header=True, padding=True)
        assert names == ("code", "item")
        # csv_rows emits [] for the middle physical empty row. The original
        # preparation counts it and landing pads its two cells to nulls.
        _same_rows(rows, [("001", "tea"), (None, None), ("002", "rice")])


def test_native_csv_pads_short_data_row_without_losing_it(tmp_path: Path) -> None:
    text = "code;item;note\n001;tea;green\n002;rice\n003;soup;hot\n"
    with _native_csv(tmp_path, text) as (con, path):
        names, rows = _read(con, path, skip=0, header=True, padding=True)
        assert names == ("code", "item", "note")
        _same_rows(
            rows,
            [("001", "tea", "green"), ("002", "rice", None), ("003", "soup", "hot")],
        )


def test_native_csv_explicit_semicolon_keeps_auto_quote_detection(tmp_path: Path) -> None:
    text = "code;item;amount\n001;'红茶;牛奶';2\n002;'米饭';3\n"
    expected: list[tuple[object, ...]] = [("001", "红茶;牛奶", "2"), ("002", "米饭", "3")]
    with _native_csv(tmp_path, text) as (con, path):
        names, automatic = _read(con, path, skip=0, header=True)
        assert names == ("code", "item", "amount")
        _same_rows(automatic, expected)
        # Only the delimiter is overridden; native quote detection stays on.
        result = con.execute(
            "SELECT * FROM read_csv(?, auto_detect=true, all_varchar=true, "
            "sample_size=-1, header=true, skip=0, delim=';')",
            [str(path)],
        )
        assert result.description is not None
        assert tuple(str(column[0]) for column in result.description) == names
        assert all(str(column[1]) == "VARCHAR" for column in result.description)
        _same_rows(result.fetchall(), expected)
