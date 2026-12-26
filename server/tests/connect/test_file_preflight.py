from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from datafoundation.connect.files.preflight import FileFailure, Inference, csv_rows, inspect


@pytest.mark.req("06:C-27")
@pytest.mark.security
@pytest.mark.parametrize("encoding", ("utf-8-sig", "utf-8", "gb18030", "utf-16"))
def test_csv_encoding_and_null(tmp_path: Path, encoding: str) -> None:
    path = tmp_path / "arbitrary-name"
    path.write_bytes("名称,值\n中国,123\n".encode(encoding))
    assert list(csv_rows(path, inspect(path))) == [["名称", "值"], ["中国", "123"]]
    path.write_bytes("名称,值\n中\x00国,123\n".encode(encoding))
    with pytest.raises(FileFailure, match="file_parse_failed"):
        list(csv_rows(path, inspect(path)))


@pytest.mark.req("06:C-28")
def test_full_stream_inference() -> None:
    values = Inference()
    for _ in range(49_999):
        values.observe("123")
    values.observe("1.25")
    assert values.kind == "decimal"
    for sample, kind in (
        (["0001", "1"], "string"),
        (["123456789012345678"], "string"),
        (["2026-12-24", "2026/12/24", "2026年12月24日"], "date"),
        (["2026-02-30"], "string"),
        (["true", "FALSE"], "boolean"),
    ):
        inferred = Inference()
        for value in sample:
            inferred.observe(value)
        assert inferred.kind == kind


def workbook(path: Path, *, bomb: bool = False, evil_xml: bool = False) -> None:
    xml = (
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheets><sheet name="Visible"/><sheet name="Hidden" state="hidden"/></sheets>'
        "</workbook>"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("xl/workbook.xml", xml)
        archive.writestr("xl/worksheets/sheet1.xml", "<sheetData><row/><row/></sheetData>")
        if bomb:
            archive.writestr("xl/huge.txt", b"x" * 200000)
        if evil_xml:
            archive.writestr(
                "xl/evil.xml", '<!DOCTYPE a [<!ENTITY x SYSTEM "file:///tmp/x">]><a>&x;</a>'
            )


@pytest.mark.security
@pytest.mark.req("06:C-29")
def test_xlsx_detect_by_header_hidden_and_unsafe_zip(tmp_path: Path) -> None:
    path = tmp_path / "not-an-xlsx-name"
    workbook(path)
    info = inspect(path)
    assert info.format == "xlsx"
    assert [(s.name, s.hidden) for s in info.sheets] == [("Visible", False), ("Hidden", True)]
    workbook(path, bomb=True)
    with pytest.raises(FileFailure, match="file_limits_exceeded"):
        inspect(path)
    workbook(path, evil_xml=True)
    with pytest.raises(FileFailure, match="file_parse_failed"):
        inspect(path)
    path.write_bytes(bytes.fromhex("d0cf11e0") + b"legacy")
    with pytest.raises(FileFailure, match="file_type_unsupported"):
        inspect(path)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("../escaped", "not allowed")
    with pytest.raises(FileFailure, match="file_type_unsupported"):
        inspect(path)


@pytest.mark.security
@pytest.mark.req("06:C-27")
def test_file_limits_and_explicit_encoding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datafoundation.connect.files import preflight

    path = tmp_path / "file"
    with pytest.raises(FileFailure):
        inspect(path)
    path.write_bytes(b"a;b\n1;2\n")
    assert list(csv_rows(path, inspect(path, encoding="utf-8"))) == [["a", "b"], ["1", "2"]]
    with pytest.raises(FileFailure):
        inspect(path, encoding="wrong")
    monkeypatch.setattr(preflight, "CSV_MAX", 1)
    with pytest.raises(FileFailure, match="file_too_large"):
        inspect(path)
    monkeypatch.setattr(preflight, "CSV_MAX", 10000)
    monkeypatch.setattr(preflight, "MAX_COLUMNS", 1)
    with pytest.raises(FileFailure, match="file_limits_exceeded"):
        list(csv_rows(path, inspect(path)))
    path.write_bytes(b'"unterminated')
    with pytest.raises(FileFailure, match="file_parse_failed"):
        list(csv_rows(path, inspect(path)))
    with pytest.raises(FileFailure):
        list(csv_rows(path, preflight.FileInfo("xlsx")))


@pytest.mark.security
@pytest.mark.req("06:C-29")
def test_extra_zip_and_xml_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datafoundation.connect.files import preflight

    path = tmp_path / "fixture"
    workbook(path)
    for key in ("XLSX_MAX", "ZIP_COUNT", "ZIP_TOTAL"):
        with monkeypatch.context() as m:
            m.setattr(preflight, key, 1)
            with pytest.raises(FileFailure):
                inspect(path)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("xl/vbaProject.bin", b"macro")
    with pytest.raises(FileFailure, match="file_type_unsupported"):
        inspect(path)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_BZIP2) as archive:
        archive.writestr("empty", b"unsupported")
    with pytest.raises(FileFailure, match="file_type_unsupported"):
        inspect(path)
    path.write_bytes(b"PK\x03\x04corrupt")
    with pytest.raises(FileFailure, match="file_type_unsupported"):
        inspect(path)
    for xml in (
        b"<!DOCTYPE a><a/>",
        b"not-xml",
        b"<not-a-workbook/>",
        b'<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>',
        b'<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        b'<sheets><sheet name="A"/><sheet name="a"/></sheets></workbook>',
    ):
        with pytest.raises(FileFailure):
            preflight._safe_workbook(xml)


@pytest.mark.req("06:C-28")
def test_additional_inference_variants() -> None:
    for value, kind in (
        ("1e3", "float"),
        ("2026-12-24 12:30", "timestamp"),
        ("2026-12-24 12:30:01", "timestamp"),
        ("", "string"),
    ):
        result = Inference()
        result.observe(value)
        assert result.kind == kind
