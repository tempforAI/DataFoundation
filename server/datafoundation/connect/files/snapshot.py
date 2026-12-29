"""Confirmed tier-one local Parquet landing using the locked worker factory.

This primitive is called only after a tenant-authorized file version/selection.
It does not register datasets or submit jobs; the caller commits metadata only
after this operation succeeds. No user SQL or arbitrary file path is accepted.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import duckdb

from datafoundation.engine.factory import SnapshotSpec
from datafoundation.engine.worker import worker_snapshot

from .preflight import MAX_CELL, MAX_COLUMNS, MAX_ROWS, FileFailure, Inference, csv_rows, inspect

_KEY = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
_SAFE_TYPES = {
    "integer": "BIGINT",
    "float": "DOUBLE",
    "boolean": "BOOLEAN",
    "date": "DATE",
    "timestamp": "TIMESTAMP",
    "string": "VARCHAR",
}


@dataclass(frozen=True)
class TextColumn:
    """One service-derived original column identity, never a requested type."""

    ordinal: int
    name: str
    logical_type: str

    def __post_init__(self) -> None:
        if (
            type(self.ordinal) is not int
            or not 1 <= self.ordinal <= MAX_COLUMNS
            or not isinstance(self.name, str)
            or not _KEY.fullmatch(self.name)
            or not isinstance(self.logical_type, str)
        ):
            raise FileFailure("file_parse_failed", "text_override")
        if self.logical_type in _SAFE_TYPES:
            return
        match = re.fullmatch(r"decimal\(([1-9][0-9]?),([0-9]{1,2})\)", self.logical_type)
        if match is not None:
            precision, scale = (int(value) for value in match.groups())
            if (
                0 <= scale <= precision <= 38
                and self.logical_type == f"decimal({precision},{scale})"
            ):
                return
        raise FileFailure("file_parse_failed", "text_override")


@dataclass(frozen=True)
class Selection:
    name: str
    sheet: str | None = None
    text_override: TextColumn | None = None


@dataclass(frozen=True)
class _Column:
    name: str
    kind: str
    decimal_dimensions: tuple[int, int] | None = None
    label: str = ""

    @property
    def logical_type(self) -> str:
        if self.kind != "decimal":
            return self.kind
        if self.decimal_dimensions is None:
            raise FileFailure("file_parse_failed", "decimal_precision")
        precision, scale = self.decimal_dimensions
        if (
            type(precision) is not int
            or type(scale) is not int
            or not 1 <= precision <= 38
            or not 0 <= scale <= precision
        ):
            raise FileFailure("file_parse_failed", "decimal_precision")
        return f"decimal({precision},{scale})"

    @property
    def engine_type(self) -> str:
        return self.logical_type.upper() if self.kind == "decimal" else _SAFE_TYPES[self.kind]


@dataclass(frozen=True)
class Landed:
    name: str
    path: str
    rows: int
    column_specs: tuple[_Column, ...]

    @property
    def columns(self) -> tuple[tuple[str, str], ...]:
        return tuple((column.name, column.kind) for column in self.column_specs)


def _directory(path: Path) -> None:
    if not path.is_absolute() or not path.is_dir() or path.resolve(strict=True) != path:
        raise FileFailure("file_parse_failed", "unsafe_directory")


def _safe_child(parent: Path, name: str) -> Path:
    _directory(parent)
    child = parent / name
    child.mkdir(mode=0o700, exist_ok=True)
    _directory(child)
    return child


def _open_upload(source: Path) -> int:
    _directory(source.parent)
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise FileFailure("file_parse_failed", "upload_not_regular")
    return fd


def _copy_upload(source: Path, target: Path, size: int, digest: str) -> None:
    # Caller supplies opaque tenant/version UUIDs, not the user filename.
    fd = _open_upload(source)
    total = 0
    h = hashlib.sha256()
    try:
        with os.fdopen(fd, "rb") as stream, target.open("xb") as out:
            while chunk := stream.read(65536):
                total += len(chunk)
                if total > size or total > 100 * 1024 * 1024:
                    raise FileFailure("file_too_large")
                h.update(chunk)
                out.write(chunk)
    except OSError:
        raise FileFailure("file_parse_failed", "upload_unavailable") from None
    if total != size or h.hexdigest() != digest:
        raise FileFailure("file_parse_failed", "upload_digest")


def _name(value: str, index: int, used: set[str]) -> str:
    if value and not value.isascii():
        # SHA-1 is the documented non-secret column naming digest only.
        name = "f_" + hashlib.sha1(value.encode(), usedforsecurity=False).hexdigest()[:8]
    else:
        name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value)
        name = re.sub(r"[^a-z0-9_]", "_", name.lower()).strip("_") or f"col_{index}"
        if name[0].isdigit():
            name = "f_" + name
    name = name[:58]
    result, suffix = name, 2
    while result in used:
        result = f"{name}_{suffix}"
        suffix += 1
    used.add(result)
    return result


def _header_labels(values: list[str], names: list[str]) -> tuple[str, ...]:
    if len(values) != len(names):
        return ("",) * len(names)
    bases = [_name(value, index + 1, set()) for index, value in enumerate(values)]
    originals, normalized = Counter(values), Counter(bases)
    return tuple(
        value
        if (
            1 <= len(value) <= 50
            and value.isprintable()
            and value == value.strip()
            and (not value.isascii() or re.search(r"[a-zA-Z0-9]", value) is not None)
            and originals[value] == 1
            and normalized[base] == 1
            and base == name
        )
        else ""
        for value, base, name in zip(values, bases, names, strict=True)
    )


def _sql_ident(name: str) -> str:
    if not _KEY.fullmatch(name):
        raise FileFailure("file_parse_failed", "column_name")
    return '"' + name + '"'


def _cast(value: str, kind: str) -> Any:
    if value == "":
        return None
    if kind == "integer":
        return int(value)
    if kind == "decimal":
        return Decimal(value)
    if kind == "float":
        return float(value)
    if kind == "boolean":
        return value.lower() == "true"
    if kind in ("date", "timestamp"):
        parts = value.split(" ")
        date_parts = re.split(r"[-/年月日]", parts[0].removesuffix("日"))
        day = date(*(int(x) for x in date_parts))
        if kind == "date":
            return day
        clock = datetime.strptime(parts[1], "%H:%M:%S" if parts[1].count(":") == 2 else "%H:%M")
        return datetime.combine(day, clock.time())
    return value


def _excel_rows(con: duckdb.DuckDBPyConnection, path: Path, sheet: str) -> Iterator[list[str]]:
    # This is a constant, internal query. Path and sheet are bound parameters.
    cursor = con.execute(
        "SELECT * FROM read_xlsx(?, sheet=?, header=false, all_varchar=true, stop_at_empty=false)",
        [str(path), sheet],
    )
    for row_number in range(500001):
        row = cursor.fetchone()
        if row is None:
            return
        if row_number == 500000 or len(row) > MAX_COLUMNS:
            raise FileFailure("file_limits_exceeded", "xlsx_rows_or_columns")
        values = ["" if v is None else str(v) for v in row]
        if any("\x00" in v for v in values):
            raise FileFailure("file_parse_failed", "nul")
        yield [v[:MAX_CELL] for v in values]


def _prepare_columns(
    rows: Callable[[], Iterator[list[str]]],
    *,
    skip_rows: int,
    header: bool,
) -> tuple[tuple[_Column, ...], int]:
    columns, count, _ = _prepare_counted_columns(
        lambda: ((values, 0) for values in rows()), skip_rows=skip_rows, header=header
    )
    return columns, count


def _prepare_counted_columns(
    rows: Callable[[], Iterator[tuple[list[str], int]]],
    *,
    skip_rows: int,
    header: bool,
) -> tuple[tuple[_Column, ...], int, int]:
    inferred: list[Inference] = []
    names: list[str] = []
    count = 0
    truncated_cells = 0
    width = 0
    started = False
    for i, (values, row_truncated_cells) in enumerate(rows()):
        if i < skip_rows or (not started and not any(values)):
            continue
        if not started:
            started = True
            width = len(values)
            if not width or width > MAX_COLUMNS:
                raise FileFailure("file_limits_exceeded", "columns")
            used: set[str] = set()
            names = [_name(v if header else "", n + 1, used) for n, v in enumerate(values)]
            inferred = [Inference() for _ in names]
            if header:
                continue
        if len(values) > width:
            raise FileFailure("file_parse_failed", "inconsistent_columns")
        for n, value in enumerate(values):
            inferred[n].observe(value)
        count += 1
        if count > MAX_ROWS:
            raise FileFailure("file_limits_exceeded", "rows")
        truncated_cells += row_truncated_cells
    if not names:
        raise FileFailure("file_parse_failed", "empty_sheet")
    columns = []
    for name, inference in zip(names, inferred, strict=True):
        kind = inference.kind
        dimensions = (
            (inference.max_integral_digits + inference.max_scale, inference.max_scale)
            if kind == "decimal"
            else None
        )
        columns.append(_Column(name, kind, dimensions))
    return tuple(columns), count, truncated_cells


def _prepare(
    rows: Callable[[], Iterator[list[str]]],
    *,
    skip_rows: int,
    header: bool,
) -> tuple[list[str], list[str], int]:
    columns, count = _prepare_columns(rows, skip_rows=skip_rows, header=header)
    return [column.name for column in columns], [column.kind for column in columns], count


def _data_rows(
    rows: Callable[[], Iterator[list[str]]],
    *,
    skip_rows: int,
    header: bool,
    on_header: Callable[[list[str]], None] | None = None,
) -> Iterator[list[str]]:
    started = False
    for i, row in enumerate(rows()):
        if i < skip_rows or (not started and not any(row)):
            continue
        if not started:
            started = True
            if header:
                if on_header is not None:
                    on_header(row)
                continue
        yield row


def _write(
    con: duckdb.DuckDBPyConnection,
    rows: Callable[[], Iterator[list[str]]],
    dest: Path,
    selection: Selection,
    *,
    skip_rows: int,
    header: bool,
    preserve_labels: bool = False,
) -> tuple[tuple[_Column, ...], int]:
    columns, count = _prepare_columns(rows, skip_rows=skip_rows, header=header)
    override = selection.text_override
    if override is not None:
        if not isinstance(override, TextColumn) or not 1 <= override.ordinal <= len(columns):
            raise FileFailure("file_parse_failed", "text_override")
        index = override.ordinal - 1
        column = columns[index]
        if column.name != override.name or column.logical_type != override.logical_type:
            raise FileFailure("file_parse_failed", "text_override")
        # Cast the original bounded CSV text directly, not a parsed date/number.
        # This same tuple is returned for catalog registration after publication.
        columns = columns[:index] + (_Column(column.name, "string"),) + columns[index + 1 :]
    names = [column.name for column in columns]
    kinds = [column.kind for column in columns]
    # Generated internal table name + allowlisted generated column identifiers and type names.
    schema = ", ".join(f"{_sql_ident(column.name)} {column.engine_type}" for column in columns)
    con.execute("DROP TABLE IF EXISTS df_file_ingest")
    con.execute(f"CREATE TEMP TABLE df_file_ingest ({schema})")
    # XLSX query and insert cannot share one cursor in-flight. For each Excel
    # table a separate locked cursor can be used via con.cursor() by caller.
    sql = "INSERT INTO df_file_ingest VALUES (" + ",".join("?" for _ in names) + ")"  # noqa: S608 -- placeholders only.
    batch = []
    seen = 0
    labels: list[str] = []

    def capture_header(values: list[str]) -> None:
        labels.extend(_header_labels(values, names))

    on_header = capture_header if preserve_labels and header else None
    for row in _data_rows(rows, skip_rows=skip_rows, header=header, on_header=on_header):
        padded = row + [""] * (len(names) - len(row))
        batch.append(tuple(_cast(v, k) for v, k in zip(padded, kinds, strict=True)))
        seen += 1
        if len(batch) >= 256:
            con.executemany(sql, batch)
            batch.clear()
    if batch:
        con.executemany(sql, batch)
    if seen != count:
        raise FileFailure("file_parse_failed", "row_count_changed")
    # Destination is worker-generated safe directory + validated identifier.
    con.execute(
        "COPY df_file_ingest TO ? (FORMAT PARQUET)", [str(dest / (selection.name + ".parquet"))]
    )
    if labels:
        columns = tuple(
            _Column(column.name, column.kind, column.decimal_dimensions, label)
            for column, label in zip(columns, labels, strict=True)
        )
    return columns, count


def land_confirmed(
    spec: SnapshotSpec,
    source_id: UUID,
    file_version: UUID,
    *,
    size: int,
    sha256: str,
    selections: tuple[Selection, ...],
    encoding: str | None = None,
    delimiter: str = ",",
    skip_rows: int = 0,
    header: bool = True,
    max_output_bytes: int = 1024 * 1024 * 1024,
) -> tuple[Landed, ...]:
    if spec.role != "worker" or spec.job_id is None:
        raise FileFailure("worker_required")
    if not isinstance(source_id, UUID) or not isinstance(file_version, UUID):
        raise FileFailure("file_parse_failed", "file_identity")
    if not 0 <= size <= 100 * 1024 * 1024 or not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise FileFailure("file_parse_failed", "upload_metadata")
    if max_output_bytes < 1:
        raise FileFailure("lake_quota_exceeded", "tenant_quota")
    if not 1 <= len(selections) <= 20 or not 0 <= skip_rows <= 10000:
        raise FileFailure("file_limits_exceeded", "selections")
    names = [s.name for s in selections]
    if len(set(names)) != len(names) or any(
        not _KEY.fullmatch(n) or n.startswith("df_") for n in names
    ):
        raise FileFailure("file_parse_failed", "dataset_name")
    tenant = str(spec.tenant_id)
    incoming = spec.data_dir / "incoming" / tenant / f"{file_version}.upload"
    root = spec.data_dir / "files" / tenant
    parent = _safe_child(root, str(source_id))
    dest = parent / str(file_version)
    stage = parent / f".land-{spec.job_id}"
    if dest.exists() or dest.is_symlink():
        raise FileFailure("file_parse_failed", "already_landed")
    stage.mkdir(mode=0o700)
    published = False
    try:
        with worker_snapshot(spec) as con:
            spill = spec.data_dir / "tmp" / "worker" / tenant / str(spec.job_id)
            raw = spill / "upload.xlsx"
            _copy_upload(incoming, raw, size, sha256)
            info = inspect(raw, encoding=encoding)
            if info.format != "csv" and any(s.text_override is not None for s in selections):
                raise FileFailure("file_parse_failed", "text_override")
            if info.format == "csv" and (len(selections) != 1 or selections[0].sheet is not None):
                raise FileFailure("file_parse_failed", "csv_selection")
            result = []
            total = 0
            for selection in selections:
                if info.format == "csv":

                    def rows() -> Iterator[list[str]]:
                        yield from csv_rows(raw, info, delimiter=delimiter)

                    columns, count = _write(
                        con,
                        rows,
                        stage,
                        selection,
                        skip_rows=skip_rows,
                        header=header,
                        preserve_labels=True,
                    )
                else:
                    sheet = selection.sheet
                    if (
                        not sheet
                        or sheet not in {s.name for s in info.sheets}
                        or "excel" not in spec.preload
                    ):
                        raise FileFailure("file_parse_failed", "xlsx_selection")
                    with con.cursor() as cursor:

                        def xlsx_rows(sheet_name: str = sheet) -> Iterator[list[str]]:
                            yield from _excel_rows(cursor, raw, sheet_name)

                        columns, count = _write(
                            con, xlsx_rows, stage, selection, skip_rows=skip_rows, header=header
                        )
                filename = selection.name + ".parquet"
                total += (stage / filename).stat().st_size
                if total > max_output_bytes:
                    raise FileFailure("lake_quota_exceeded", "tenant_quota")
                (stage / filename).chmod(0o400)
                result.append(
                    Landed(
                        selection.name,
                        str((dest / filename).relative_to(spec.data_dir)),
                        count,
                        columns,
                    )
                )
        if dest.exists() or dest.is_symlink():
            raise FileFailure("file_parse_failed", "already_landed")
        stage.rename(dest)
        published = True
        return tuple(result)
    except (duckdb.Error, OSError, ValueError, ArithmeticError):
        raise FileFailure("file_parse_failed") from None
    finally:
        if not published and stage.exists():
            shutil.rmtree(stage)
