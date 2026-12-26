"""Bounded single-sheet OOXML export using only the Python standard library.

All cells are inline text (including numbers, to preserve exact decimals and
large integers). No Formula, VBA, external link, shared-string expansion, or
user-controlled ZIP member/relationship. ZIP_STORED provides a conservative
disk/file-size bound with no compression expansion surprise on readback.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import zipfile
from collections.abc import Iterable, Sequence
from pathlib import Path
from uuid import UUID
from xml.sax.saxutils import escape

from .files import (
    MAX_BYTES,
    MAX_ROW_CHARS,
    MAX_ROWS,
    Artifact,
    ExportFileError,
    _directory,
    safe_cell,
)

_MAX_CELL = 32767
_X_ESCAPE = re.compile(r"_x[0-9a-fA-F]{4}_")
_XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACK = "http://schemas.openxmlformats.org/package/2006/relationships"
_CT = "http://schemas.openxmlformats.org/package/2006/content-types"
_PARTS = {
    "[Content_Types].xml": (
        f'{_XML}<Types xmlns="{_CT}">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        "</Types>"
    ).encode(),
    "_rels/.rels": (
        f'{_XML}<Relationships xmlns="{_PACK}">'
        f'<Relationship Id="rId1" Type="{_REL}/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    ).encode(),
    "xl/workbook.xml": (
        f'{_XML}<workbook xmlns="{_MAIN}" xmlns:r="{_REL}">'
        '<sheets><sheet name="Export" sheetId="1" r:id="rId1"/></sheets></workbook>'
    ).encode(),
    "xl/_rels/workbook.xml.rels": (
        f'{_XML}<Relationships xmlns="{_PACK}">'
        f'<Relationship Id="rId1" Type="{_REL}/worksheet" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    ).encode(),
}
_SHEET = "xl/worksheets/sheet1.xml"
_HEAD = f'{_XML}<worksheet xmlns="{_MAIN}"><sheetData>'.encode()
_TAIL = b"</sheetData></worksheet>"
# 5 fixed entries, central-directory and ZIP64 headers. ZIP_STORED means
# sheet bytes are exact; reserve a generous fixed overhead for the ZIP framing.
_RESERVED = sum(map(len, _PARTS.values())) + 4096


def _cell_text(value: object) -> str:
    text = safe_cell(value)
    if len(text) > _MAX_CELL:
        raise ExportFileError("xlsx cell exceeds format limit")
    if any(
        not (
            code in (9, 10, 13)
            or 0x20 <= code <= 0xD7FF
            or 0xE000 <= code <= 0xFFFD
            or 0x10000 <= code <= 0x10FFFF
        )
        for code in map(ord, text)
    ):
        # No silent loss of invalid XML controls/surrogates.
        raise ExportFileError("xlsx cell has unsupported XML character")
    if len(text.encode("utf-16-le")) // 2 > _MAX_CELL:
        raise ExportFileError("xlsx cell exceeds format limit")
    # Never allow an apparent OOXML escape in source text to change meaning.
    text = _X_ESCAPE.sub(lambda match: "_x005F_" + match.group()[1:], text)
    return escape(text, {"\r": "&#13;"})


def _column_ref(index: int) -> str:
    name = ""
    while index:
        index, rem = divmod(index - 1, 26)
        name = chr(65 + rem) + name
    return name


def _row(values: Sequence[object], number: int) -> bytes:
    parts = [f'<row r="{number}">']
    count = 0
    for i, value in enumerate(values, 1):
        text = _cell_text(value)
        count += len(text)
        if count > MAX_ROW_CHARS:
            raise ExportFileError("xlsx row exceeds memory bound")
        parts.append(
            f'<c r="{_column_ref(i)}{number}" t="inlineStr">'
            f'<is><t xml:space="preserve">{text}</t></is></c>'
        )
    parts.append("</row>")
    return "".join(parts).encode("utf-8")


def write_xlsx(
    root: Path,
    tenant: UUID,
    columns: Sequence[str],
    rows: Iterable[Sequence[object]],
    *,
    max_rows: int = MAX_ROWS,
    max_bytes: int = MAX_BYTES,
) -> Artifact:
    if (
        type(max_rows) is not int
        or not 1 <= max_rows <= MAX_ROWS
        or type(max_bytes) is not int
        or not _RESERVED < max_bytes <= MAX_BYTES
        or not 1 <= len(columns) <= 1024
    ):
        raise ExportFileError("xlsx export bounds invalid")
    head = _HEAD + _row(columns, 1)
    available = max_bytes - _RESERVED
    if len(head) + len(_TAIL) > available:
        raise ExportFileError("xlsx header exceeds bound")
    name = secrets.token_urlsafe(24) + ".xlsx"
    with _directory(root, tenant, create=True) as directory:
        fd = -1
        created = False
        try:
            fd = os.open(
                name,
                os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=directory,
            )
            created = True
            with os.fdopen(fd, "w+b") as stream:
                fd = -1
                count, size = 0, len(head)
                truncated_by = None
                with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED) as archive:
                    for member, content in _PARTS.items():
                        archive.writestr(member, content)
                    with archive.open(_SHEET, "w", force_zip64=True) as sheet:
                        sheet.write(head)
                        for row in rows:
                            if count >= max_rows:
                                truncated_by = "rows"
                                break
                            if len(row) != len(columns):
                                raise ExportFileError("xlsx row shape invalid")
                            encoded = _row(row, count + 2)
                            if size + len(encoded) + len(_TAIL) > available:
                                truncated_by = "bytes"
                                break
                            sheet.write(encoded)
                            size += len(encoded)
                            count += 1
                        sheet.write(_TAIL)
                actual = stream.tell()
                if actual > max_bytes:
                    raise ExportFileError("xlsx file exceeds bound")
                stream.flush()
                os.fsync(stream.fileno())
                stream.seek(0)
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
                os.fchmod(stream.fileno(), 0o400)
            os.fsync(directory)
            return Artifact(
                f"incoming/{tenant}/exports/{name}",
                digest,
                count,
                actual,
                truncated_by is not None,
                truncated_by,
            )
        except BaseException:
            if fd != -1:
                os.close(fd)
            if created:
                try:
                    os.unlink(name, dir_fd=directory)
                except FileNotFoundError:
                    pass
            raise
