"""Normal single-column CSV text correction through the original page/service.

All sessions, metadata, and transactions are in-memory fixtures. This checks the
original locked query and recorded queue calls, not PostgreSQL concurrency.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import httpx
import pytest

from datafoundation.api import routes as api_routes
from datafoundation.connect.files import routes
from datafoundation.connect.files.service import FileService, UploadOptions
from datafoundation.connect.files.snapshot import Selection
from datafoundation.connect.service import SourceService
from datafoundation.store import Database, Tx
from datafoundation.tenancy.principal import Principal
from tests.connect.test_file_service_unit import (
    JOB,
    NOW,
    PRINCIPAL,
    SOURCE,
    USER,
    VERSION,
    MemoryDB,
    MemoryTx,
)
from tests.support.apptest import make_app

PREVIEW, NEXT_PREVIEW = UUID(int=801), UUID(int=802)
SECOND = replace(PRINCIPAL, session_id=UUID(int=804))
HEADERS = {"cookie": "__Host-df_session=first; __Host-df_csrf=csrf", "x-csrf-token": "csrf"}
SECOND_HEADERS = {**HEADERS, "cookie": "__Host-df_session=second; __Host-df_csrf=csrf"}
PATH = f"/api/v1/file-versions/{VERSION}/land"
_OLD_LOCK = """SELECT f.status,f.format,f.sheets::text,f.original_deleted_at,
                    j.status AS job_status
                    FROM df.file_versions f LEFT JOIN df.df_jobs j ON j.id=f.job_id
                    WHERE f.id=$1 FOR UPDATE OF f"""


def _sheets() -> list[dict[str, Any]]:
    return [
        {
            "name": "CSV",
            "hidden": False,
            "selected": True,
            "rows": 3,
            "cols": 3,
            "columns": [
                {"name": "day", "type": "date", "logical_type": "date"},
                {"name": "amount", "type": "decimal", "logical_type": "decimal(7,3)"},
                {"name": "note", "type": "string", "logical_type": "string"},
            ],
        }
    ]


class LandTx(MemoryTx):
    def __init__(self) -> None:
        super().__init__()
        assert self.row is not None
        self.row.update(
            id=VERSION,
            file_name="fictional.csv",
            size_bytes=90,
            sha256="0" * 64,
            encoding="utf-8",
            encoding_confidence=None,
            options=json.dumps(UploadOptions(encoding="utf-8", delimiter=",").json()),
            sheets=json.dumps(_sheets()),
            job_id=PREVIEW,
            preview_job=True,
            error_code="",
            created_at=NOW,
            parsed_at=NOW,
        )

    async def execute(self, sql: str, *args: Any) -> str:
        result = await super().execute(sql, *args)
        assert self.row is not None
        if "SET options=$2::jsonb,status='uploaded',job_id=$3" in sql:
            self.row.update(
                options=args[1], status="uploaded", job_id=args[2], job_status="pending"
            )
        elif sql == "UPDATE df.file_versions SET job_id=$2 WHERE id=$1":
            self.row.update(job_id=args[1], job_status="pending", preview_job=False)
        return result


class Permission:
    async def _permission(
        self, tx: Tx, principal: Principal, source: UUID, *, manage: bool
    ) -> None:
        assert principal in (PRINCIPAL, SECOND)
        assert principal.name == PRINCIPAL.name and source == SOURCE


def _corrected(column: str = "day", preview: UUID = PREVIEW) -> dict[str, Any]:
    return {
        "expected_preview_job_id": str(preview),
        "sheets": [
            {
                "name": "CSV",
                "table_name": "chosen",
                "column_overrides": {column: {"type": "string"}},
            }
        ],
        "write_mode": "replace",
    }


def _queue(tx: LandTx) -> list[dict[str, Any]]:
    return [json.loads(args[3]) for sql, args in tx.calls if "INSERT INTO df.df_jobs" in sql]


def _writes(tx: LandTx) -> list[str]:
    return [
        sql for sql, _ in tx.calls if "INSERT INTO" in sql or sql.lstrip().startswith("UPDATE ")
    ]


def _lock(tx: LandTx) -> str:
    matches = [sql for sql, _ in tx.calls if "f.sheets::text" in sql]
    assert len(matches) == 1
    return matches[0]


def _known_stale(response: httpx.Response, tx: LandTx) -> None:
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "file_version_not_ready"
    assert error["details"] == {"limit": "preview_changed"}
    assert _queue(tx) == [] and _writes(tx) == []
    assert "FOR UPDATE OF f" in _lock(tx)


@pytest.fixture
def setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[httpx.AsyncClient, LandTx, FileService]:
    tx = LandTx()
    fs = FileService(
        cast(Database, MemoryDB(tx)),
        cast(SourceService, Permission()),
        tmp_path.resolve(),
        tier=1,
    )
    app = make_app(routers=[routes.router])

    async def principal(db: Any, token: str) -> Principal:
        sessions = {"first": PRINCIPAL, "second": SECOND}
        assert token in sessions
        return sessions[token]

    monkeypatch.setattr(api_routes, "resolve_session", principal)
    monkeypatch.setattr(routes, "_service", lambda request: fs)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://df.test")
    return client, tx, fs


@pytest.mark.parametrize("shape", ("omitted", "empty", "null-condition"))
@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_default_http_keeps_original_service_arguments(
    shape: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Principal, UUID, tuple[Selection, ...], str]] = []

    class LegacyService:
        async def land(
            self,
            principal: Principal,
            version: UUID,
            selections: tuple[Selection, ...],
            *,
            write_mode: str,
        ) -> UUID:
            calls.append((principal, version, selections, write_mode))
            return JOB

    async def principal(*args: Any) -> Principal:
        return PRINCIPAL

    body: dict[str, Any] = {"sheets": [{"name": "CSV", "table_name": "chosen"}]}
    if shape != "omitted":
        body["sheets"][0]["column_overrides"] = {}
    if shape == "null-condition":
        body["expected_preview_job_id"] = None
    app = make_app(routers=[routes.router])
    monkeypatch.setattr(api_routes, "resolve_session", principal)
    monkeypatch.setattr(routes, "_service", lambda request: LegacyService())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://df.test"
    ) as client:
        response = await client.post(PATH, headers=HEADERS, json=body)
    assert response.status_code == 202 and response.json() == {"job_id": str(JOB)}
    assert calls == [(PRINCIPAL, VERSION, (Selection("chosen", "CSV"),), "replace")]


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_default_service_keeps_original_sql_calls_and_queue(
    setup: tuple[httpx.AsyncClient, LandTx, FileService],
) -> None:
    client, tx, fs = setup
    async with client:
        assert await fs.land(PRINCIPAL, VERSION, (Selection("chosen"),)) == JOB
    assert len(tx.calls) == 8
    assert _lock(tx) == _OLD_LOCK
    assert _queue(tx) == [
        {
            "phase": "land",
            "actor_id": str(USER),
            "selections": [{"name": "chosen", "sheet": None}],
        }
    ]


@pytest.mark.parametrize(
    ("column", "ordinal", "logical"),
    (("day", 1, "date"), ("amount", 2, "decimal(7,3)")),
    ids=("observed-date", "observed-decimal"),
)
@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_current_preview_enqueues_only_derived_single_text_descriptor(
    setup: tuple[httpx.AsyncClient, LandTx, FileService],
    column: str,
    ordinal: int,
    logical: str,
) -> None:
    client, tx, _ = setup
    async with client:
        response = await client.post(PATH, headers=HEADERS, json=_corrected(column))
    assert response.status_code == 202 and response.json() == {"job_id": str(JOB)}
    assert len(tx.calls) == 8
    assert _queue(tx) == [
        {
            "phase": "land",
            "actor_id": str(USER),
            "selections": [
                {
                    "name": "chosen",
                    "sheet": None,
                    "text_override": {"ordinal": ordinal, "name": column, "logical_type": logical},
                }
            ],
        }
    ]
    sql = "".join(_lock(tx).split())
    assert "FORUPDATEOFf" in sql and "f.job_id" in sql
    assert "j.tenant_id=f.tenant_id" in sql
    assert "j.kind='file_ingest'" in sql and "j.target_id=f.id" in sql
    assert "j.payload->>'phase'='parse'" in sql


@pytest.mark.parametrize(
    "overrides",
    (
        pytest.param({}, id="condition-with-empty-override"),
        pytest.param([], id="list-shape"),
        pytest.param(None, id="null-shape"),
        pytest.param({"day": "string"}, id="scalar-value"),
        pytest.param({"day": {}}, id="missing-type"),
        pytest.param({"day": None}, id="null-value"),
        pytest.param({"day": {"type": True}}, id="boolean-type"),
        pytest.param({"day": {"type": "integer"}}, id="unsupported-integer"),
        pytest.param({"day": {"type": "date"}}, id="unsupported-date"),
        pytest.param({"day": {"type": "string", "label": "day"}}, id="extra-option"),
        pytest.param({"day": {"type": "string"}, "amount": {"type": "string"}}, id="two-columns"),
        pytest.param({"not_returned": {"type": "string"}}, id="not-returned-name"),
        pytest.param({"Day": {"type": "string"}}, id="not-canonical-name"),
    ),
)
@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_unsupported_override_contract_is_422_without_enqueue(
    setup: tuple[httpx.AsyncClient, LandTx, FileService], overrides: Any
) -> None:
    client, tx, _ = setup
    body = _corrected()
    body["sheets"][0]["column_overrides"] = overrides
    async with client:
        response = await client.post(PATH, headers=HEADERS, json=body)
    assert response.status_code == 422
    assert _queue(tx) == [] and _writes(tx) == []


@pytest.mark.parametrize(
    ("present", "value"),
    (
        (False, None),
        (True, None),
        (True, "not-a-uuid"),
        (True, []),
        (True, 7),
        (True, PREVIEW.hex),
        (True, PREVIEW.urn),
        (True, "{" + str(PREVIEW) + "}"),
    ),
    ids=(
        "missing",
        "null",
        "not-uuid",
        "list",
        "number",
        "compact-uuid",
        "urn-uuid",
        "braced-uuid",
    ),
)
@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_text_override_requires_a_uuid_preview_condition(
    setup: tuple[httpx.AsyncClient, LandTx, FileService], present: bool, value: Any
) -> None:
    client, tx, _ = setup
    body = _corrected()
    if present:
        body["expected_preview_job_id"] = value
    else:
        body.pop("expected_preview_job_id")
    async with client:
        response = await client.post(PATH, headers=HEADERS, json=body)
    assert response.status_code == 422
    assert _queue(tx) == [] and _writes(tx) == []


@pytest.mark.parametrize(
    "change",
    ("duplicate-name", "missing-columns", "wrong-width", "hidden", "unselected", "two-sheets"),
)
@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_override_uses_only_complete_unique_returned_csv_metadata(
    setup: tuple[httpx.AsyncClient, LandTx, FileService], change: str
) -> None:
    client, tx, _ = setup
    sheets = _sheets()
    sheet = sheets[0]
    if change == "duplicate-name":
        sheet["columns"][1]["name"] = "day"
    elif change == "missing-columns":
        sheet.pop("columns")
    elif change == "wrong-width":
        sheet["cols"] = 4
    elif change == "hidden":
        sheet["hidden"] = True
    elif change == "unselected":
        sheet["selected"] = False
    else:
        sheets.append(dict(sheet))
    assert tx.row is not None
    tx.row["sheets"] = json.dumps(sheets)
    async with client:
        response = await client.post(PATH, headers=HEADERS, json=_corrected())
    assert response.status_code == 422
    assert _queue(tx) == [] and _writes(tx) == []


@pytest.mark.parametrize("change", ("append", "xlsx", "wrong-sheet", "two-sheets"))
@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_text_override_does_not_enable_other_landing_modes(
    setup: tuple[httpx.AsyncClient, LandTx, FileService], change: str
) -> None:
    client, tx, _ = setup
    body = _corrected()
    assert tx.row is not None
    if change == "append":
        body["write_mode"] = "append"
    elif change == "xlsx":
        tx.row["format"] = "xlsx"
    elif change == "wrong-sheet":
        body["sheets"][0]["name"] = "Worksheet"
    else:
        body["sheets"].append({"name": "Other", "table_name": "other"})
    async with client:
        response = await client.post(PATH, headers=HEADERS, json=body)
    assert response.status_code == 422
    assert _queue(tx) == [] and _writes(tx) == []


@pytest.mark.parametrize("change", ("different-job", "not-completed-parse-binding"))
@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_changed_preview_is_known_409_with_no_recorded_write(
    setup: tuple[httpx.AsyncClient, LandTx, FileService], change: str
) -> None:
    client, tx, _ = setup
    assert tx.row is not None
    tx.row["job_id" if change == "different-job" else "preview_job"] = (
        NEXT_PREVIEW if change == "different-job" else False
    )
    async with client:
        response = await client.post(PATH, headers=HEADERS, json=_corrected())
    _known_stale(response, tx)


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_two_normal_sessions_same_columns_cannot_confirm_an_old_generation(
    setup: tuple[httpx.AsyncClient, LandTx, FileService],
) -> None:
    client, tx, _ = setup
    version_path = f"/api/v1/file-versions/{VERSION}"
    assert SECOND.user_id == PRINCIPAL.user_id and SECOND.session_id != PRINCIPAL.session_id
    async with client:
        first = await client.get(version_path, headers=HEADERS)
        assert first.status_code == 200 and first.json()["job_id"] == str(PREVIEW)
        original_sheets = first.json()["sheets"]
        tx.job = NEXT_PREVIEW
        reparse = await client.post(
            version_path + "/reparse", headers=SECOND_HEADERS, json={"options": {}}
        )
        assert reparse.status_code == 202 and reparse.json() == {"job_id": str(NEXT_PREVIEW)}
        assert tx.row is not None and tx.row["status"] == "uploaded"
        # Normal recorded parse completion, without a real queue or database.
        tx.row.update(status="ready", job_status="done", preview_job=True, parsed_at=NOW)
        assert json.loads(tx.row["sheets"]) == original_sheets
        tx.calls.clear()
        stale = await client.post(PATH, headers=HEADERS, json=_corrected())
        _known_stale(stale, tx)
        # A separate explicit read/reselection uses the newly completed generation.
        refreshed = await client.get(version_path, headers=HEADERS)
        assert refreshed.status_code == 200
        assert refreshed.json()["job_id"] == str(NEXT_PREVIEW)
        assert refreshed.json()["sheets"] == original_sheets
        tx.calls.clear()
        tx.job = JOB
        accepted = await client.post(PATH, headers=HEADERS, json=_corrected(preview=NEXT_PREVIEW))
        assert accepted.status_code == 202 and len(_queue(tx)) == 1


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_same_preview_waiting_for_job_completion_is_not_reported_as_changed(
    setup: tuple[httpx.AsyncClient, LandTx, FileService],
) -> None:
    client, tx, _ = setup
    assert tx.row is not None
    tx.row.update(status="ready", job_id=PREVIEW, job_status="running", preview_job=True)
    async with client:
        response = await client.post(PATH, headers=HEADERS, json=_corrected())
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "file_version_not_ready" and "details" not in error
    assert _queue(tx) == [] and _writes(tx) == []
    assert "FOR UPDATE OF f" in _lock(tx)
