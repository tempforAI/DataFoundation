"""Normal stored CSV count projection using the original memory service fixtures.

These tests are not database or authorization evidence. The original successful
view call and its one existing SELECT/permission call are unchanged.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest

from datafoundation.connect.files.service import FileService
from datafoundation.connect.service import SourceService
from datafoundation.store import Database
from tests.connect.test_csv_truncated_cells import _upload
from tests.connect.test_file_service_unit import (
    PRINCIPAL,
    TENANT,
    VERSION,
    Authorize,
    MemoryDB,
    MemoryTx,
)


def _sheet(**patch: Any) -> dict[str, Any]:
    return {
        "name": "CSV",
        "hidden": False,
        "selected": True,
        "rows": 3,
        "cols": 2,
        "columns": [
            {"name": "code", "type": "string", "logical_type": "string"},
            {"name": "item", "type": "string", "logical_type": "string"},
        ],
        **patch,
    }


def _without_count(sheet: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in sheet.items() if key != "truncated_cells"}


async def _view(
    tmp_path: Path,
    sheets: list[dict[str, Any]],
    expected_sheets: list[dict[str, Any]],
    *,
    status: str = "ready",
    format_name: str = "csv",
) -> None:
    tx, permissions = MemoryTx(), Authorize()
    assert tx.row is not None
    stored = {
        **tx.row,
        "status": status,
        "format": format_name,
        "sheets": json.dumps(sheets, ensure_ascii=False),
    }
    tx.row = dict(stored)
    service = FileService(
        cast(Database, MemoryDB(tx)),
        cast(SourceService, permissions),
        tmp_path.resolve(),
        tier=1,
    )
    result = await service.view(PRINCIPAL, VERSION)
    assert tx.row == stored
    assert permissions.calls == [False]
    assert len(tx.calls) == 1
    sql, args = tx.calls[0]
    assert " ".join(sql.split()) == (
        "SELECT id,source_id,file_name,size_bytes,sha256,format,encoding,"
        " encoding_confidence,options::text,sheets::text,status,error_code,"
        " error_details::text,job_id,original_deleted_at,created_at,parsed_at"
        " FROM df.file_versions WHERE id=$1"
    )
    assert args == (VERSION,)
    assert result == {
        **stored,
        "options": {},
        "sheets": expected_sheets,
        "error_details": None,
    }


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("patch", "expected"),
    [
        pytest.param({}, None, id="historical-missing-is-unknown"),
        pytest.param({"truncated_cells": 1}, 1, id="positive-one"),
        pytest.param({"truncated_cells": 6}, 6, id="positive-grid-size"),
        pytest.param({"truncated_cells": 0}, None, id="zero-is-not-reported"),
        pytest.param({"truncated_cells": -1}, None, id="negative-is-unknown"),
        pytest.param({"truncated_cells": True}, None, id="boolean-is-not-count"),
        pytest.param({"truncated_cells": 1.5}, None, id="fraction-is-not-count"),
        pytest.param({"truncated_cells": "1"}, None, id="text-is-not-count"),
        pytest.param({"truncated_cells": None}, None, id="null-is-unknown"),
        pytest.param({"truncated_cells": 7}, None, id="larger-than-grid"),
        pytest.param({"truncated_cells": 9_007_199_254_740_992}, None, id="not-safe-integer"),
    ],
)
async def test_csv_view_keeps_only_known_positive_counts(
    tmp_path: Path, patch: dict[str, Any], expected: int | None
) -> None:
    sheet = _sheet(**patch)
    expected_sheet = _without_count(sheet)
    if expected is not None:
        expected_sheet["truncated_cells"] = expected
    await _view(tmp_path, [sheet], [expected_sheet])


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "patch",
    [
        pytest.param({"name": "Sheet1"}, id="not-csv-sheet-name"),
        pytest.param({"hidden": True}, id="hidden"),
        pytest.param({"selected": False}, id="not-selected"),
        pytest.param({"rows": None}, id="missing-row-count"),
        pytest.param({"rows": True}, id="boolean-rows"),
        pytest.param({"rows": -1}, id="negative-rows"),
        pytest.param({"rows": 0}, id="zero-rows"),
        pytest.param({"cols": 0}, id="zero-columns"),
        pytest.param({"cols": True}, id="boolean-columns"),
        pytest.param({"rows": 9_007_199_254_740_992}, id="not-safe-rows"),
        pytest.param({"columns": []}, id="column-list-length"),
        pytest.param({"columns": [{"name": "code"}, {"name": ""}]}, id="empty-column-name"),
        pytest.param({"columns": [{"name": "code"}, {"name": " \t "}]}, id="blank-column-name"),
    ],
)
async def test_csv_view_omits_count_but_preserves_other_sheet_metadata(
    tmp_path: Path, patch: dict[str, Any]
) -> None:
    sheet = _sheet(truncated_cells=1, **patch)
    await _view(tmp_path, [sheet], [_without_count(sheet)])


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "format_name"),
    [("uploaded", "csv"), ("parsing", "csv"), ("failed", "csv"), ("ready", "xlsx")],
    ids=["uploaded", "parsing", "failed", "xlsx"],
)
async def test_csv_view_omits_stored_count_outside_ready_csv(
    tmp_path: Path, status: str, format_name: str
) -> None:
    sheet = _sheet(truncated_cells=1)
    await _view(tmp_path, [sheet], [_without_count(sheet)], status=status, format_name=format_name)


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_csv_view_omits_count_when_csv_sheet_is_not_unique(tmp_path: Path) -> None:
    sheets = [_sheet(truncated_cells=1), _sheet(truncated_cells=2)]
    await _view(tmp_path, sheets, [_without_count(sheet) for sheet in sheets])


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_csv_preview_metadata_reaches_original_memory_view(tmp_path: Path) -> None:
    upload = _upload(
        tmp_path, "code;item\n001;" + "茶" * 32768 + "\n", tenant=TENANT, version=VERSION
    )
    sheet = upload.preview()
    expected = _sheet(rows=1, truncated_cells=1)
    await _view(tmp_path, [sheet], [expected])
    upload.unchanged()
