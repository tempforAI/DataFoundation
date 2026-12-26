"""Real streaming OOXML security and disk-format tests."""

from pathlib import Path
from uuid import uuid4
from zipfile import ZIP_STORED, ZipFile

import pytest
from defusedxml import ElementTree  # type: ignore[import-untyped]

from datafoundation.gateway.exports.files import ExportFileError, open_artifact
from datafoundation.gateway.exports.xlsx import write_xlsx


@pytest.mark.security
@pytest.mark.req("15:V-23")
def test_xlsx_inline_text_no_formula_macro_external_links(tmp_path: Path) -> None:
    tenant = uuid4()
    artifact = write_xlsx(
        tmp_path,
        tenant,
        ["=header", "xml"],
        [
            ('=HYPERLINK("https://example.invalid")', "<>&"),
            ("+cmd", "-12"),
            ("@X", "\tformula"),
            ("\rX", "_x0041_"),
            ("999999999999999999.123", None),
        ],
    )
    path = tmp_path / artifact.relative
    assert path.suffix == ".xlsx" and path.stat().st_mode & 0o777 == 0o400
    assert artifact.rows == 5 and not artifact.truncated
    with open_artifact(
        tmp_path, tenant, artifact.relative, artifact.bytes, artifact.sha256
    ) as stream:
        with ZipFile(stream) as zip:
            assert set(zip.namelist()) == {
                "[Content_Types].xml",
                "_rels/.rels",
                "xl/workbook.xml",
                "xl/_rels/workbook.xml.rels",
                "xl/worksheets/sheet1.xml",
            }
            assert all(item.compress_type == ZIP_STORED for item in zip.infolist())
            for name in zip.namelist():
                data = zip.read(name)
                ElementTree.fromstring(data)
                assert b"TargetMode=" not in data and b"<f>" not in data
            root = ElementTree.fromstring(zip.read("xl/worksheets/sheet1.xml"))
            ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            cells = root.findall(".//x:c", ns)
            assert all(c.get("t") == "inlineStr" for c in cells)
            values = [c.findtext(".//x:t", namespaces=ns) for c in cells]
            assert values[:4] == [
                "'=header",
                "xml",
                '\'=HYPERLINK("https://example.invalid")',
                "<>&",
            ]
            assert values[4:] == [
                "'+cmd",
                "'-12",
                "'@X",
                "'\tformula",
                "'\rX",
                "_x005F_x0041_",
                "999999999999999999.123",
                "",
            ]


@pytest.mark.security
@pytest.mark.req("15:V-27")
def test_xlsx_row_byte_bounds_and_invalid_xml_cleanup(tmp_path: Path) -> None:
    tenant = uuid4()
    first = write_xlsx(tmp_path, tenant, ["id"], [(1,), (2,)], max_rows=1)
    assert first.rows == 1 and first.truncated_by == "rows"
    second = write_xlsx(tmp_path, tenant, ["id"], [("x" * 1000,)] * 20, max_bytes=8192)
    assert second.bytes <= 8192 and second.rows < 20 and second.truncated_by == "bytes"
    existing = set((tmp_path / "incoming" / str(tenant) / "exports").iterdir())
    for value in ("\x00", "a\ud800", "x" * 32768, "😀" * 16384):
        with pytest.raises(ExportFileError):
            write_xlsx(tmp_path, tenant, ["id"], [(value,)])
        assert set((tmp_path / "incoming" / str(tenant) / "exports").iterdir()) == existing
    with pytest.raises(ExportFileError):
        write_xlsx(tmp_path, tenant, ["id"], [(1, 2)])
    assert set((tmp_path / "incoming" / str(tenant) / "exports").iterdir()) == existing
    with pytest.raises(ExportFileError):
        write_xlsx(tmp_path, tenant, ["id"], [], max_bytes=100)
