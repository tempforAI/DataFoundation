"""Validate untrusted file bytes before worker parser or engine access."""

from __future__ import annotations

import codecs
import csv
import re
import stat
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
from typing import cast
from xml.etree import ElementTree

from charset_normalizer import from_bytes
from defusedxml import ElementTree as SafeXML  # type: ignore[import-untyped]
from defusedxml.common import DefusedXmlException  # type: ignore[import-untyped]

CSV_MAX = 100 * 1024 * 1024
XLSX_MAX = 20 * 1024 * 1024
ZIP_TOTAL = 200 * 1024 * 1024
ZIP_COUNT = 10000
MAX_ROWS = 2_000_000
MAX_COLUMNS = 500
MAX_CELL = 32767
ENCODINGS = {"utf-8", "utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "gb18030", "big5", "latin-1"}


class FileFailure(RuntimeError):
    def __init__(self, code: str, limit: str = "") -> None:
        self.code, self.limit = code, limit
        super().__init__(code)


@dataclass(frozen=True)
class Worksheet:
    name: str
    hidden: bool


@dataclass(frozen=True)
class FileInfo:
    format: str
    encoding: str | None = None
    sheets: tuple[Worksheet, ...] = ()
    confidence: float | None = None


def _encoding(sample: bytes, override: str | None) -> tuple[str, float | None]:
    if override:
        if override not in ENCODINGS:
            raise FileFailure("file_parse_failed", "encoding")
        return override, None
    if sample.startswith(codecs.BOM_UTF8):
        return "utf-8-sig", 1.0
    if sample.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16", 1.0
    # Incremental decode avoids rejecting a UTF-8 multibyte sequence cut at
    # the 1MiB sampling boundary.
    try:
        codecs.getincrementaldecoder("utf-8")("strict").decode(sample, final=False)
        return "utf-8", 1.0
    except UnicodeDecodeError:
        pass
    match = from_bytes(sample, cp_isolation=["gb18030", "big5", "utf_16", "latin_1"]).best()
    if match is None:
        raise FileFailure("file_parse_failed", "encoding_override_required")
    name = match.encoding.replace("_", "-")
    if name not in ENCODINGS:
        raise FileFailure("file_parse_failed", "encoding_override_required")
    # The detector's textual coherence is a heuristic, not a probability.
    return name, max(0.0, min(1.0, match.coherence))


def _safe_workbook(raw: bytes) -> tuple[Worksheet, ...]:
    # Defused XML prohibits DTDs/entities/external resolution even if the
    # preliminary ZIP/XML byte checks misclassify an input.
    try:
        decoded = raw.decode("utf-8-sig", errors="strict")
        if "\x00" in decoded or re.search(r"<!\s*(?:DOCTYPE|ENTITY)", decoded, re.I):
            raise FileFailure("file_parse_failed", "xml_declaration")
        # The declaration cannot override our checked UTF-8 decoding.
        root = cast(
            ElementTree.Element,
            SafeXML.fromstring(
                decoded, forbid_dtd=True, forbid_entities=True, forbid_external=True
            ),
        )
    except (UnicodeError, ElementTree.ParseError, DefusedXmlException):
        raise FileFailure("file_parse_failed", "workbook_xml") from None
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    if root.tag != ns + "workbook":
        raise FileFailure("file_type_unsupported")
    sheets = []
    names = set()
    for child in root.findall(ns + "sheets/" + ns + "sheet"):
        name = child.get("name", "")
        if not name or len(name) > 31 or name.casefold() in names:
            raise FileFailure("file_parse_failed", "worksheet_name")
        names.add(name.casefold())
        sheets.append(Worksheet(name, child.get("state", "visible") != "visible"))
    if not sheets:
        raise FileFailure("file_type_unsupported")
    return tuple(sheets)


def _xlsx(path: Path) -> FileInfo:
    if path.stat().st_size > XLSX_MAX:
        raise FileFailure("file_too_large", "xlsx")
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if len(infos) > ZIP_COUNT:
                raise FileFailure("file_limits_exceeded", "zip_entries")
            if sum(i.file_size for i in infos) > ZIP_TOTAL:
                raise FileFailure("file_limits_exceeded", "zip_expanded_bytes")
            seen = set()
            for info in infos:
                name = info.filename
                p = PurePosixPath(name)
                if (
                    name in seen
                    or p.is_absolute()
                    or ".." in p.parts
                    or "\\" in name
                    or ":" in name
                    or stat.S_ISLNK(info.external_attr >> 16)
                    or info.flag_bits & 1
                ):
                    raise FileFailure("file_type_unsupported", "unsafe_zip_member")
                seen.add(name)
                if info.file_size and info.file_size > info.compress_size * 100:
                    raise FileFailure("file_limits_exceeded", "zip_ratio")
                if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise FileFailure("file_type_unsupported", "zip_compression")
                if "vbaproject" in name.lower() or name.lower().startswith("xl/externallinks/"):
                    raise FileFailure("file_type_unsupported", "active_workbook")
            if "xl/workbook.xml" not in seen or "[Content_Types].xml" not in seen:
                raise FileFailure("file_type_unsupported")
            with archive.open("xl/workbook.xml") as stream:
                raw = stream.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                raise FileFailure("file_limits_exceeded", "workbook_xml")
            # Validate/decompress bounded entries once to confirm declared CRC,
            # size and ratio. Reject XML directives beyond workbook too.
            for info in infos:
                if info.is_dir():
                    continue
                total = 0
                xml = info.filename.lower().endswith((".xml", ".rels"))
                tail = b""
                with archive.open(info) as stream:
                    while chunk := stream.read(65536):
                        total += len(chunk)
                        if total > info.file_size or total > info.compress_size * 100:
                            raise FileFailure("file_limits_exceeded", "zip_ratio")
                        if xml:
                            combined = tail + chunk
                            if b"\x00" in combined or re.search(
                                rb"<!\s*(?:DOCTYPE|ENTITY)", combined, re.I
                            ):
                                raise FileFailure("file_parse_failed", "xml_declaration")
                            tail = combined[-64:]
                if total != info.file_size:
                    raise FileFailure("file_parse_failed", "zip_size")
        return FileInfo("xlsx", sheets=_safe_workbook(raw))
    except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
        if isinstance(exc, FileFailure):
            raise
        raise FileFailure("file_type_unsupported", "zip_invalid") from None


def inspect(path: Path, *, encoding: str | None = None) -> FileInfo:
    if path.is_symlink() or not path.is_file():
        raise FileFailure("file_type_unsupported")
    if path.stat().st_size > CSV_MAX:
        raise FileFailure("file_too_large", "csv")
    with path.open("rb") as stream:
        sample = stream.read(1024 * 1024)
    if sample.startswith(b"PK\x03\x04"):
        return _xlsx(path)
    if sample.startswith(b"\xd0\xcf\x11\xe0"):
        raise FileFailure("file_type_unsupported", "legacy_or_encrypted_excel")
    chosen, confidence = _encoding(sample, encoding)
    return FileInfo("csv", encoding=chosen, confidence=confidence)


def csv_rows(path: Path, info: FileInfo, *, delimiter: str = "auto") -> Iterator[list[str]]:
    """Bound all rows/columns/field text, no evaluation of formula-like text."""
    for values, _ in _csv_rows_with_truncation(path, info, delimiter=delimiter):
        yield values


def _csv_rows_with_truncation(
    path: Path, info: FileInfo, *, delimiter: str = "auto"
) -> Iterator[tuple[list[str], int]]:
    """Yield bounded values and each decoded row's truncated-cell count."""
    if (
        info.format != "csv"
        or info.encoding not in ENCODINGS
        or (delimiter != "auto" and len(delimiter) != 1)
    ):
        raise FileFailure("file_parse_failed", "csv_options")
    try:
        with path.open("r", encoding=info.encoding, errors="strict", newline="") as stream:
            sample = stream.read(65536)
            stream.seek(0)
            # Sniff quotes even with an explicit separator; keep the reader's
            # existing defaults except for a detected ordinary single quote.
            quotechar = '"'
            delimiters = ",;\t|" if delimiter == "auto" else delimiter
            try:
                dialect = csv.Sniffer().sniff(sample, delimiters=delimiters)
            except csv.Error:
                if delimiter == "auto":
                    delimiter = ","
            else:
                if delimiter == "auto":
                    delimiter = dialect.delimiter
                if dialect.quotechar == "'":
                    quotechar = "'"
            reader = csv.reader(stream, delimiter=delimiter, quotechar=quotechar, strict=True)
            for i, row in enumerate(reader):
                if i > MAX_ROWS or len(row) > MAX_COLUMNS:
                    raise FileFailure("file_limits_exceeded", "csv_rows_or_columns")
                if any("\x00" in value for value in row):
                    raise FileFailure("file_parse_failed", "nul")
                values: list[str] = []
                truncated_cells = 0
                for value in row:
                    truncated_cells += len(value) > MAX_CELL
                    values.append(value[:MAX_CELL])
                yield values, truncated_cells
    except (UnicodeError, csv.Error):
        raise FileFailure("file_parse_failed", "csv_encoding_or_syntax") from None


_INTEGER = re.compile(r"^-?\d{1,18}$", re.ASCII)
_DECIMAL = re.compile(r"^-?\d{1,20}\.\d{1,10}$", re.ASCII)
_IDENT = re.compile(r"^-?(?:0\d+|\d{16,})$", re.ASCII)
_DATE = (
    re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$"),
    re.compile(r"^(\d{4})/(\d{1,2})/(\d{1,2})$"),
    re.compile(r"^(\d{4})年(\d{1,2})月(\d{1,2})日$"),
)


def _is_date(value: str) -> bool:
    match = None
    for pattern in _DATE:
        match = pattern.fullmatch(value)
        if match:
            break
    if not match:
        return False
    try:
        date(*(int(i) for i in match.groups()))
        return True
    except ValueError:
        return False


def _is_timestamp(value: str) -> bool:
    parts = value.split(" ")
    if len(parts) != 2 or not _is_date(parts[0]):
        return False
    try:
        datetime.strptime(parts[1], "%H:%M:%S" if parts[1].count(":") == 2 else "%H:%M")
        return True
    except ValueError:
        return False


@dataclass
class Inference:
    """Intersect candidate types over the entire stream, never sample rows."""

    integer: bool = True
    decimal: bool = True
    floating: bool = True
    boolean: bool = True
    date: bool = True
    timestamp: bool = True
    forced_string: bool = False
    seen: bool = False
    max_integral_digits: int = 0
    max_scale: int = 0

    def observe(self, value: str) -> None:
        if value == "":
            return
        self.seen = True
        self.forced_string |= bool(_IDENT.fullmatch(value))
        integer = bool(_INTEGER.fullmatch(value))
        decimal = integer or bool(_DECIMAL.fullmatch(value))
        self.integer &= integer
        self.decimal &= decimal
        if decimal:
            integral, _, fraction = value.removeprefix("-").partition(".")
            self.max_integral_digits = max(self.max_integral_digits, len(integral.lstrip("0")))
            self.max_scale = max(self.max_scale, len(fraction))
        try:
            self.floating &= Decimal(value).is_finite()
        except InvalidOperation:
            self.floating = False
        self.boolean &= value.lower() in ("true", "false")
        self.date &= _is_date(value)
        self.timestamp &= _is_timestamp(value)

    @property
    def kind(self) -> str:
        if not self.seen or self.forced_string:
            return "string"
        for possible, kind in (
            (self.integer, "integer"),
            (self.decimal, "decimal"),
            (self.floating, "float"),
            (self.boolean, "boolean"),
            (self.date, "date"),
            (self.timestamp, "timestamp"),
        ):
            if possible:
                return kind
        return "string"
