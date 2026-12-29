"""C-28: the original CSV preview infers every returned column over all rows.

Both uploads belong to this test. The short file is an exact byte prefix of the
full file, including the header. This exercises the unchanged worker preview,
not a queued job, a database, landing, or a browser.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from datafoundation.connect.files.routes import ReparseBody
from datafoundation.connect.files.task import _preview

TENANT = UUID(int=4101)
VERSIONS = (UUID(int=4102), UUID(int=4103))
ATTEMPTS = (UUID(int=4104), UUID(int=4105))
DATES = ("2026-12-24", "2026/12/24", "2026年12月24日")


def _identity(path: Path) -> tuple[int, int, int, int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns


@pytest.mark.req("06:C-28")
def test_full_column_preview_promotes_only_after_late_decimal(tmp_path: Path) -> None:
    header = b"code,identifier,business_day,amount\n"
    rows = [
        (
            f"0001,999999999999999999,{DATES[(number - 1) % 3]},"
            f"{'1.25' if number == 50_000 else '123'}\n"
        ).encode()
        for number in range(1, 50_001)
    ]
    prefix = header + b"".join(rows[:1000])
    full = header + b"".join(rows)
    assert len(rows) == 50_000
    assert all(row.endswith(b",123\n") for row in rows[:-1])
    assert rows[-1].endswith(b",1.25\n")
    assert full.startswith(prefix)
    assert prefix.count(b"\n") == 1001 and full.count(b"\n") == 50_001
    assert 0 < len(prefix) < len(full) <= 4 * 1024 * 1024

    root = tmp_path.resolve()
    incoming = root / "incoming" / str(TENANT)
    files = root / "files" / str(TENANT)
    spill = root / "tmp" / "worker" / str(TENANT)
    extensions = root / "extensions"
    for directory in (incoming, files, spill, extensions):
        directory.mkdir(parents=True)
    assert len(set(VERSIONS)) == len(set(ATTEMPTS)) == 2
    assert set(VERSIONS).isdisjoint(ATTEMPTS)
    records: list[tuple[Path, tuple[int, int, int, int, int], str]] = []
    previews: list[tuple[str, str, float | None, list[dict[str, Any]]]] = []

    for version, attempt, data, count, kind, logical_type in (
        (VERSIONS[0], ATTEMPTS[0], prefix, 1000, "integer", "integer"),
        (VERSIONS[1], ATTEMPTS[1], full, 50_000, "decimal", "decimal(5,2)"),
    ):
        original = incoming / f"{version}.upload"
        with original.open("xb") as stream:
            assert stream.write(data) == len(data)
        before = _identity(original)
        digest = hashlib.sha256(data).hexdigest()
        records.append((original, before, digest))
        wire = {
            "options": {
                "encoding": "utf-8",
                "delimiter": ",",
                "skip_rows": 0,
                "header": True,
                "format": "csv",
                "sheets": [],
            }
        }
        body = ReparseBody.model_validate(wire)
        options = body.options.options()
        assert options.json() == {
            "encoding": "utf-8",
            "delimiter": ",",
            "skip_rows": 0,
            "header": True,
            "format_hint": "csv",
            "sheets": [],
        }
        assert not (spill / str(attempt)).exists()
        preview = _preview(root, extensions, TENANT, version, attempt, len(data), digest, options)
        previews.append(preview)
        assert preview[:3] == ("csv", "utf-8", None)
        assert preview[3] == [
            {
                "name": "CSV",
                "hidden": False,
                "selected": True,
                "rows": count,
                "cols": 4,
                "columns": [
                    {"name": "code", "type": "string", "logical_type": "string"},
                    {"name": "identifier", "type": "string", "logical_type": "string"},
                    {"name": "business_day", "type": "date", "logical_type": "date"},
                    {"name": "amount", "type": kind, "logical_type": logical_type},
                ],
            }
        ]
        assert _identity(original) == before
        assert hashlib.sha256(original.read_bytes()).hexdigest() == digest
        assert list(spill.iterdir()) == []
        assert list(files.iterdir()) == []
        assert list(extensions.iterdir()) == []

    assert len(records) == len(previews) == 2
    assert records[0][1][:2] != records[1][1][:2]
    assert set(incoming.iterdir()) == {record[0] for record in records}
    for original, before, digest in records:
        assert _identity(original) == before
        assert hashlib.sha256(original.read_bytes()).hexdigest() == digest
    assert not list(root.rglob("*.parquet"))
    # Retain only these two owned uploads for the workflow's independent
    # post-test identity/size audit, followed by cleanup of its own directory.
    observed = {
        "prefix_rows": previews[0][3][0]["rows"],
        "full_rows": previews[1][3][0]["rows"],
        "columns": previews[1][3][0]["cols"],
        "prefix_amount": previews[0][3][0]["columns"][3]["logical_type"],
        "full_amount": previews[1][3][0]["columns"][3]["logical_type"],
        "prefix_bytes": records[0][0].stat().st_size,
        "full_bytes": records[1][0].stat().st_size,
    }
    print("C41_COLUMN_PREVIEWS " + json.dumps(observed, sort_keys=True))
