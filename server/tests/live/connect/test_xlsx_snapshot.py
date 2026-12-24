from __future__ import annotations

import hashlib
import os
import zipfile
from pathlib import Path
from uuid import uuid4

import pytest

from datafoundation.connect.files.preflight import inspect
from datafoundation.connect.files.snapshot import Selection, land_confirmed
from datafoundation.engine.factory import SnapshotSpec, open_locked_snapshot


@pytest.mark.live
@pytest.mark.req("06:C-29")
@pytest.mark.req("06:C-30")
def test_real_excel_extension_mid_empty_row(tmp_path: Path) -> None:
    extensions = Path(os.environ.get("DF_TEST_ENGINE_EXT_DIR", "/opt/df/duckdb_extensions"))
    if not extensions.is_dir():
        pytest.skip("verified Excel extension directory required")
    tenant, source, version = uuid4(), uuid4(), uuid4()
    root = tmp_path.resolve()
    for rel in (f"incoming/{tenant}", f"files/{tenant}", f"tmp/worker/{tenant}"):
        (root / rel).mkdir(parents=True)
    raw = root / "incoming" / str(tenant) / f"{version}.upload"
    content = (
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"'
        "/>"
        '<Override PartName="/xl/worksheets/sheet1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/'
        ">"
        '<Override PartName="/xl/worksheets/sheet2.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/'
        ">"
        "</Types>"
    )
    rels = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument'
        '" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    wb = (
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Data" sheetId="1" r:id="rId1"/>'
        '<sheet name="Hidden" sheetId="2" state="hidden" r:id="rId2"/></sheets></workbook>'
    )
    wbr = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet2.xml"/>'
        "</Relationships>"
    )
    sheet = (
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<dimension ref="A1:B4"/><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>code</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>amount</t></is></c></row>'
        '<row r="2"><c r="A2" t="inlineStr"><is><t>001</t></is></c><c r="B2"><v>12</v></c></row>'
        '<row r="3"/>'
        '<row r="4"><c r="A4" t="inlineStr"><is><t>002</t></is></c><c r="B4"><v>1.5</v></c></row>'
        "</sheetData></worksheet>"
    )
    with zipfile.ZipFile(raw, "w") as archive:
        for name, value in {
            "[Content_Types].xml": content,
            "_rels/.rels": rels,
            "xl/workbook.xml": wb,
            "xl/_rels/workbook.xml.rels": wbr,
            "xl/worksheets/sheet1.xml": sheet,
            "xl/worksheets/sheet2.xml": sheet,
        }.items():
            archive.writestr(name, value)
    assert [(s.name, s.hidden) for s in inspect(raw).sheets] == [("Data", False), ("Hidden", True)]
    data = raw.read_bytes()
    spec = SnapshotSpec(
        root, extensions.resolve(), tenant, role="worker", job_id=uuid4(), preload=("excel",)
    )
    results = land_confirmed(
        spec,
        source,
        version,
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        selections=(Selection("chosen", "Data"),),
    )
    result = results[0]
    assert result.rows == 3
    assert result.columns == (("code", "string"), ("amount", "decimal"))
    con = open_locked_snapshot(SnapshotSpec(root, extensions.resolve(), tenant))
    try:
        assert con.execute(
            "SELECT code FROM read_parquet(?)", [str(root / result.path)]
        ).fetchall() == [("001",), (None,), ("002",)]
    finally:
        con.close()
