"""Normal quoted CSV values through the original preview and snapshot path.

These bounded, fictional uploads use the unchanged six-field request options,
native factories and first-time landing. They do not exercise the registered
job, a database, an external source, or a production read-only mount. This
candidate is not a statement that native dialect support has been verified.
"""

from __future__ import annotations

import hashlib
import stat
from datetime import date
from pathlib import Path
from uuid import UUID

import duckdb
import pytest

from datafoundation.connect.files.routes import ReparseBody
from datafoundation.connect.files.snapshot import Selection, land_confirmed
from datafoundation.connect.files.task import _preview
from datafoundation.engine.factory import SnapshotSpec, open_locked_snapshot

# Fixed input, deliberately independent of the expected-row construction below.
# The first 256 data rows have a quoted separator; row 257 is an empty item.
_BATCH_TEXT = """code;item;day
0001;'茶;米';2026-01-02
0002;'茶;米';2026-01-02
0003;'茶;米';2026-01-02
0004;'茶;米';2026-01-02
0005;'茶;米';2026-01-02
0006;'茶;米';2026-01-02
0007;'茶;米';2026-01-02
0008;'茶;米';2026-01-02
0009;'茶;米';2026-01-02
0010;'茶;米';2026-01-02
0011;'茶;米';2026-01-02
0012;'茶;米';2026-01-02
0013;'茶;米';2026-01-02
0014;'茶;米';2026-01-02
0015;'茶;米';2026-01-02
0016;'茶;米';2026-01-02
0017;'茶;米';2026-01-02
0018;'茶;米';2026-01-02
0019;'茶;米';2026-01-02
0020;'茶;米';2026-01-02
0021;'茶;米';2026-01-02
0022;'茶;米';2026-01-02
0023;'茶;米';2026-01-02
0024;'茶;米';2026-01-02
0025;'茶;米';2026-01-02
0026;'茶;米';2026-01-02
0027;'茶;米';2026-01-02
0028;'茶;米';2026-01-02
0029;'茶;米';2026-01-02
0030;'茶;米';2026-01-02
0031;'茶;米';2026-01-02
0032;'茶;米';2026-01-02
0033;'茶;米';2026-01-02
0034;'茶;米';2026-01-02
0035;'茶;米';2026-01-02
0036;'茶;米';2026-01-02
0037;'茶;米';2026-01-02
0038;'茶;米';2026-01-02
0039;'茶;米';2026-01-02
0040;'茶;米';2026-01-02
0041;'茶;米';2026-01-02
0042;'茶;米';2026-01-02
0043;'茶;米';2026-01-02
0044;'茶;米';2026-01-02
0045;'茶;米';2026-01-02
0046;'茶;米';2026-01-02
0047;'茶;米';2026-01-02
0048;'茶;米';2026-01-02
0049;'茶;米';2026-01-02
0050;'茶;米';2026-01-02
0051;'茶;米';2026-01-02
0052;'茶;米';2026-01-02
0053;'茶;米';2026-01-02
0054;'茶;米';2026-01-02
0055;'茶;米';2026-01-02
0056;'茶;米';2026-01-02
0057;'茶;米';2026-01-02
0058;'茶;米';2026-01-02
0059;'茶;米';2026-01-02
0060;'茶;米';2026-01-02
0061;'茶;米';2026-01-02
0062;'茶;米';2026-01-02
0063;'茶;米';2026-01-02
0064;'茶;米';2026-01-02
0065;'茶;米';2026-01-02
0066;'茶;米';2026-01-02
0067;'茶;米';2026-01-02
0068;'茶;米';2026-01-02
0069;'茶;米';2026-01-02
0070;'茶;米';2026-01-02
0071;'茶;米';2026-01-02
0072;'茶;米';2026-01-02
0073;'茶;米';2026-01-02
0074;'茶;米';2026-01-02
0075;'茶;米';2026-01-02
0076;'茶;米';2026-01-02
0077;'茶;米';2026-01-02
0078;'茶;米';2026-01-02
0079;'茶;米';2026-01-02
0080;'茶;米';2026-01-02
0081;'茶;米';2026-01-02
0082;'茶;米';2026-01-02
0083;'茶;米';2026-01-02
0084;'茶;米';2026-01-02
0085;'茶;米';2026-01-02
0086;'茶;米';2026-01-02
0087;'茶;米';2026-01-02
0088;'茶;米';2026-01-02
0089;'茶;米';2026-01-02
0090;'茶;米';2026-01-02
0091;'茶;米';2026-01-02
0092;'茶;米';2026-01-02
0093;'茶;米';2026-01-02
0094;'茶;米';2026-01-02
0095;'茶;米';2026-01-02
0096;'茶;米';2026-01-02
0097;'茶;米';2026-01-02
0098;'茶;米';2026-01-02
0099;'茶;米';2026-01-02
0100;'茶;米';2026-01-02
0101;'茶;米';2026-01-02
0102;'茶;米';2026-01-02
0103;'茶;米';2026-01-02
0104;'茶;米';2026-01-02
0105;'茶;米';2026-01-02
0106;'茶;米';2026-01-02
0107;'茶;米';2026-01-02
0108;'茶;米';2026-01-02
0109;'茶;米';2026-01-02
0110;'茶;米';2026-01-02
0111;'茶;米';2026-01-02
0112;'茶;米';2026-01-02
0113;'茶;米';2026-01-02
0114;'茶;米';2026-01-02
0115;'茶;米';2026-01-02
0116;'茶;米';2026-01-02
0117;'茶;米';2026-01-02
0118;'茶;米';2026-01-02
0119;'茶;米';2026-01-02
0120;'茶;米';2026-01-02
0121;'茶;米';2026-01-02
0122;'茶;米';2026-01-02
0123;'茶;米';2026-01-02
0124;'茶;米';2026-01-02
0125;'茶;米';2026-01-02
0126;'茶;米';2026-01-02
0127;'茶;米';2026-01-02
0128;'茶;米';2026-01-02
0129;'茶;米';2026-01-02
0130;'茶;米';2026-01-02
0131;'茶;米';2026-01-02
0132;'茶;米';2026-01-02
0133;'茶;米';2026-01-02
0134;'茶;米';2026-01-02
0135;'茶;米';2026-01-02
0136;'茶;米';2026-01-02
0137;'茶;米';2026-01-02
0138;'茶;米';2026-01-02
0139;'茶;米';2026-01-02
0140;'茶;米';2026-01-02
0141;'茶;米';2026-01-02
0142;'茶;米';2026-01-02
0143;'茶;米';2026-01-02
0144;'茶;米';2026-01-02
0145;'茶;米';2026-01-02
0146;'茶;米';2026-01-02
0147;'茶;米';2026-01-02
0148;'茶;米';2026-01-02
0149;'茶;米';2026-01-02
0150;'茶;米';2026-01-02
0151;'茶;米';2026-01-02
0152;'茶;米';2026-01-02
0153;'茶;米';2026-01-02
0154;'茶;米';2026-01-02
0155;'茶;米';2026-01-02
0156;'茶;米';2026-01-02
0157;'茶;米';2026-01-02
0158;'茶;米';2026-01-02
0159;'茶;米';2026-01-02
0160;'茶;米';2026-01-02
0161;'茶;米';2026-01-02
0162;'茶;米';2026-01-02
0163;'茶;米';2026-01-02
0164;'茶;米';2026-01-02
0165;'茶;米';2026-01-02
0166;'茶;米';2026-01-02
0167;'茶;米';2026-01-02
0168;'茶;米';2026-01-02
0169;'茶;米';2026-01-02
0170;'茶;米';2026-01-02
0171;'茶;米';2026-01-02
0172;'茶;米';2026-01-02
0173;'茶;米';2026-01-02
0174;'茶;米';2026-01-02
0175;'茶;米';2026-01-02
0176;'茶;米';2026-01-02
0177;'茶;米';2026-01-02
0178;'茶;米';2026-01-02
0179;'茶;米';2026-01-02
0180;'茶;米';2026-01-02
0181;'茶;米';2026-01-02
0182;'茶;米';2026-01-02
0183;'茶;米';2026-01-02
0184;'茶;米';2026-01-02
0185;'茶;米';2026-01-02
0186;'茶;米';2026-01-02
0187;'茶;米';2026-01-02
0188;'茶;米';2026-01-02
0189;'茶;米';2026-01-02
0190;'茶;米';2026-01-02
0191;'茶;米';2026-01-02
0192;'茶;米';2026-01-02
0193;'茶;米';2026-01-02
0194;'茶;米';2026-01-02
0195;'茶;米';2026-01-02
0196;'茶;米';2026-01-02
0197;'茶;米';2026-01-02
0198;'茶;米';2026-01-02
0199;'茶;米';2026-01-02
0200;'茶;米';2026-01-02
0201;'茶;米';2026-01-02
0202;'茶;米';2026-01-02
0203;'茶;米';2026-01-02
0204;'茶;米';2026-01-02
0205;'茶;米';2026-01-02
0206;'茶;米';2026-01-02
0207;'茶;米';2026-01-02
0208;'茶;米';2026-01-02
0209;'茶;米';2026-01-02
0210;'茶;米';2026-01-02
0211;'茶;米';2026-01-02
0212;'茶;米';2026-01-02
0213;'茶;米';2026-01-02
0214;'茶;米';2026-01-02
0215;'茶;米';2026-01-02
0216;'茶;米';2026-01-02
0217;'茶;米';2026-01-02
0218;'茶;米';2026-01-02
0219;'茶;米';2026-01-02
0220;'茶;米';2026-01-02
0221;'茶;米';2026-01-02
0222;'茶;米';2026-01-02
0223;'茶;米';2026-01-02
0224;'茶;米';2026-01-02
0225;'茶;米';2026-01-02
0226;'茶;米';2026-01-02
0227;'茶;米';2026-01-02
0228;'茶;米';2026-01-02
0229;'茶;米';2026-01-02
0230;'茶;米';2026-01-02
0231;'茶;米';2026-01-02
0232;'茶;米';2026-01-02
0233;'茶;米';2026-01-02
0234;'茶;米';2026-01-02
0235;'茶;米';2026-01-02
0236;'茶;米';2026-01-02
0237;'茶;米';2026-01-02
0238;'茶;米';2026-01-02
0239;'茶;米';2026-01-02
0240;'茶;米';2026-01-02
0241;'茶;米';2026-01-02
0242;'茶;米';2026-01-02
0243;'茶;米';2026-01-02
0244;'茶;米';2026-01-02
0245;'茶;米';2026-01-02
0246;'茶;米';2026-01-02
0247;'茶;米';2026-01-02
0248;'茶;米';2026-01-02
0249;'茶;米';2026-01-02
0250;'茶;米';2026-01-02
0251;'茶;米';2026-01-02
0252;'茶;米';2026-01-02
0253;'茶;米';2026-01-02
0254;'茶;米';2026-01-02
0255;'茶;米';2026-01-02
0256;'茶;米';2026-01-02
0257;;2026-01-03
"""


def _case(name: str) -> tuple[str, str, str, int, list[tuple[str, str | None, date]]]:
    if name == "double_quote_utf8_comma":
        return (
            'code,item,day\n001,"红茶,牛奶",2026-01-02\n002,,2026-01-03\n',
            "utf-8",
            ",",
            0,
            [("001", "红茶,牛奶", date(2026, 1, 2)), ("002", None, date(2026, 1, 3))],
        )
    if name == "single_quote_utf8_auto":
        return (
            "code;item;day\n001;'红茶;牛奶';2026-01-02\n002;;2026-01-03\n",
            "utf-8",
            "auto",
            0,
            [("001", "红茶;牛奶", date(2026, 1, 2)), ("002", None, date(2026, 1, 3))],
        )
    if name == "single_quote_utf8_semicolon":
        return (
            "code;item;day\n001;'红茶;牛奶';2026-01-02\n002;;2026-01-03\n",
            "utf-8",
            ";",
            0,
            [("001", "红茶;牛奶", date(2026, 1, 2)), ("002", None, date(2026, 1, 3))],
        )
    if name == "single_quote_gb18030_skip_two":
        return (
            "测试说明\n仅作合成\ncode;item;day\n"
            "001;'红茶;牛奶';2026-01-02\n002;;2026-01-03\n",
            "gb18030",
            ";",
            2,
            [("001", "红茶;牛奶", date(2026, 1, 2)), ("002", None, date(2026, 1, 3))],
        )
    if name == "single_quote_gb18030_batch_257":
        # Oracle is not obtained from either CSV decoding or serialization.
        expected: list[tuple[str, str | None, date]] = [
            (format(number, "04d"), "茶;米", date(2026, 1, 2)) for number in range(1, 257)
        ]
        return (
            _BATCH_TEXT,
            "gb18030",
            ";",
            0,
            [*expected, ("0257", None, date(2026, 1, 3))],
        )
    raise AssertionError("unknown fixed quoted CSV case")


@pytest.mark.req("06:C-30")
@pytest.mark.parametrize(
    "case",
    (
        "double_quote_utf8_comma",
        "single_quote_utf8_auto",
        "single_quote_utf8_semicolon",
        "single_quote_gb18030_skip_two",
        "single_quote_gb18030_batch_257",
    ),
)
def test_quoted_csv_preview_and_first_snapshot_values(tmp_path: Path, case: str) -> None:
    assert duckdb.__version__ == "2.0.1"
    text, encoding, delimiter, skip_rows, expected_values = _case(case)
    expected_count = 257 if case == "single_quote_gb18030_batch_257" else 2
    assert len(expected_values) == expected_count
    if expected_count == 257:
        assert expected_values[:2] == [
            ("0001", "茶;米", date(2026, 1, 2)),
            ("0002", "茶;米", date(2026, 1, 2)),
        ]
        assert expected_values[255:] == [
            ("0256", "茶;米", date(2026, 1, 2)),
            ("0257", None, date(2026, 1, 3)),
        ]

    tenant, source, version, preview_job, landing_job = (
        UUID(int=value) for value in range(901, 906)
    )
    root = tmp_path.resolve()
    incoming = root / "incoming" / str(tenant)
    files = root / "files" / str(tenant)
    spill_parent = root / "tmp" / "worker" / str(tenant)
    extensions = root / "extensions"
    for directory in (incoming, files, spill_parent, extensions):
        directory.mkdir(parents=True)

    data = text.encode(encoding)
    assert 0 < len(data) <= 16 * 1024
    digest = hashlib.sha256(data).hexdigest()
    original = incoming / f"{version}.upload"
    with original.open("xb") as stream:
        assert stream.write(data) == len(data)
    original_stat = original.stat()
    original_identity = (
        original_stat.st_dev,
        original_stat.st_ino,
        original_stat.st_mode,
        original_stat.st_size,
        original_stat.st_mtime_ns,
    )
    options = ReparseBody.model_validate(
        {
            "options": {
                "encoding": encoding,
                "delimiter": delimiter,
                "skip_rows": skip_rows,
                "header": True,
                "format": None,
                "sheets": [],
            }
        }
    ).options.options()
    assert options.json() == {
        "encoding": encoding,
        "delimiter": delimiter,
        "skip_rows": skip_rows,
        "header": True,
        "format_hint": None,
        "sheets": [],
    }
    preview = _preview(root, extensions, tenant, version, preview_job, len(data), digest, options)
    assert preview == (
        "csv",
        encoding,
        None,
        [
            {
                "name": "CSV",
                "hidden": False,
                "selected": True,
                "rows": expected_count,
                "cols": 3,
                "columns": [
                    {"name": "code", "type": "string", "logical_type": "string"},
                    {"name": "item", "type": "string", "logical_type": "string"},
                    {"name": "day", "type": "date", "logical_type": "date"},
                ],
            }
        ],
    )
    assert original.read_bytes() == data
    assert list(spill_parent.iterdir()) == []
    assert list(files.iterdir()) == []

    destination = files / str(source) / str(version) / "quoted_goods.parquet"
    assert not destination.parent.exists()
    spec = SnapshotSpec(root, extensions, tenant, role="worker", job_id=landing_job)
    assert spec.preload == ()
    outputs = land_confirmed(
        spec,
        source,
        version,
        size=len(data),
        sha256=digest,
        selections=(Selection(name="quoted_goods"),),
        encoding=options.encoding,
        delimiter=options.delimiter,
        skip_rows=options.skip_rows,
        header=options.header,
    )
    assert len(outputs) == 1
    output = outputs[0]
    assert (output.name, output.path, output.rows) == (
        "quoted_goods",
        str(destination.relative_to(root)),
        expected_count,
    )
    assert [
        (column.name, column.logical_type, column.engine_type) for column in output.column_specs
    ] == [
        ("code", "string", "VARCHAR"),
        ("item", "string", "VARCHAR"),
        ("day", "date", "DATE"),
    ]
    assert destination.is_file()
    assert stat.S_IMODE(destination.stat().st_mode) == 0o400
    assert destination.read_bytes()[:4] == b"PAR1"
    assert list(files.rglob("*.parquet")) == [destination]
    assert {item.name for item in destination.parent.parent.iterdir()} == {str(version)}
    assert list(spill_parent.iterdir()) == []
    assert original.read_bytes() == data

    # Only the original server-role factory and one bound, owned Parquet.
    connection = open_locked_snapshot(SnapshotSpec(root, extensions, tenant))
    try:
        rows = connection.execute(
            "SELECT code,item,day,typeof(code),typeof(item),typeof(day) "
            "FROM read_parquet(?) ORDER BY code",
            [str(destination)],
        ).fetchall()
    finally:
        connection.close()
    assert len(rows) == expected_count
    if expected_count == 257:
        assert rows[:2] == [
            ("0001", "茶;米", date(2026, 1, 2), "VARCHAR", "VARCHAR", "DATE"),
            ("0002", "茶;米", date(2026, 1, 2), "VARCHAR", "VARCHAR", "DATE"),
        ]
        assert rows[255:] == [
            ("0256", "茶;米", date(2026, 1, 2), "VARCHAR", "VARCHAR", "DATE"),
            ("0257", None, date(2026, 1, 3), "VARCHAR", "VARCHAR", "DATE"),
        ]
    assert rows == [(*values, "VARCHAR", "VARCHAR", "DATE") for values in expected_values]

    final_stat = original.stat()
    assert (
        final_stat.st_dev,
        final_stat.st_ino,
        final_stat.st_mode,
        final_stat.st_size,
        final_stat.st_mtime_ns,
    ) == original_identity
    assert original.read_bytes() == data
    assert hashlib.sha256(original.read_bytes()).hexdigest() == digest
    assert list(spill_parent.iterdir()) == []
    assert list(extensions.iterdir()) == []
    assert list(incoming.iterdir()) == [original]
    assert list(files.rglob("*.parquet")) == [destination]
