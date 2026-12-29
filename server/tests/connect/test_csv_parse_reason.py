"""Normal owned CSV parse failure -> recorded update -> existing authorized GET.

Only tiny job-owned CSV files and in-memory sessions/transactions are used.
The recording transaction models the supplied JSON merge; it does not execute
PostgreSQL CASE/JSONB, queue leasing, or a worker daemon.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import httpx
import pytest

from datafoundation.api import routes as api_routes
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.connect.files import routes, task
from datafoundation.connect.files.preflight import FileFailure
from datafoundation.connect.files.service import FileService, UploadOptions
from datafoundation.connect.service import SourceService
from datafoundation.jobs.errors import JobFailed
from datafoundation.jobs.queue import Job
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.store import Database
from datafoundation.tenancy.principal import Principal
from tests.connect.test_file_service_unit import (
    JOB,
    NOW,
    PRINCIPAL,
    SOURCE,
    TENANT,
    VERSION,
    Authorize,
)
from tests.support.apptest import make_app

PRIVATE = "_df_csv_parse_reason"
PUBLIC = {"csv_parse_reason": "inconsistent_columns"}
NEXT_JOB = UUID(int=932)
OPTIONS = UploadOptions(encoding="utf-8", delimiter=",")
WIDTH = b"code,amount\n001,1,2\n"
HEADERS = {"cookie": "__Host-df_session=fixture"}
VIEW_KEYS = (
    "id",
    "source_id",
    "file_name",
    "size_bytes",
    "sha256",
    "format",
    "encoding",
    "encoding_confidence",
    "options",
    "sheets",
    "status",
    "error_code",
    "error_details",
    "job_id",
    "original_deleted_at",
    "created_at",
    "parsed_at",
)


class ReasonTx:
    def __init__(self, data: bytes, format: str | None = None) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.row: dict[str, Any] = {
            "id": VERSION,
            "source_id": SOURCE,
            "file_name": "fictional.csv",
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "format": format,
            "encoding": "",
            "encoding_confidence": None,
            "options": json.dumps(OPTIONS.json()),
            "sheets": "[]",
            "status": "uploaded",
            "error_code": "",
            "error_details": None,
            "job_id": JOB,
            "original_deleted_at": None,
            "created_at": NOW,
            "parsed_at": None,
            "lifecycle": "enabled",
            "type": "file",
            "job_status": "running",
        }

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        if "FROM df.sources" in sql:
            return {"type": "file", "lifecycle": "enabled"}
        if "FROM df.file_versions f" in sql:
            if "f.job_id=$2" in sql:
                assert args[0] == VERSION
                return dict(self.row) if args[1] == self.row["job_id"] else None
            return dict(self.row)
        if "FROM df.file_versions WHERE id=$1" in sql:
            assert args == (VERSION,)
            return {key: self.row[key] for key in VIEW_KEYS}
        raise AssertionError(sql)

    def _record_details(self, sql: str, supplied: str | None = None) -> None:
        if PRIVATE not in sql:
            return
        details = json.loads(self.row["error_details"]) if self.row["error_details"] else {}
        details.pop(PRIVATE, None)
        if supplied is not None:
            # The marker is the actual worker argument, never inferred here
            # from bytes, exceptions, status, or a hand-made positive fixture.
            details.update(json.loads(supplied))
        had_details = self.row["error_details"] is not None
        self.row["error_details"] = (
            json.dumps(details) if had_details or supplied is not None else None
        )

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        if "df_worker_heartbeats" in sql:
            return True
        if "SELECT id FROM df.df_jobs" in sql:
            assert args == (self.row["job_id"], "worker", 1)
            assert "locked_until>=clock_timestamp() FOR UPDATE" in sql
            return self.row["job_id"]
        if "INSERT INTO df.df_jobs" in sql:
            return NEXT_JOB
        if "UPDATE df.file_versions SET status='ready'" in sql:
            assert args[:2] == (VERSION, self.row["job_id"])
            self.row.update(
                status="ready",
                format=args[2],
                encoding=args[3],
                sheets=args[4],
                encoding_confidence=args[5],
                error_code="",
                parsed_at=NOW,
            )
            self._record_details(sql)
            return VERSION
        raise AssertionError(sql)

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((sql, args))
        if "UPDATE df.file_versions SET status='parsing'" in sql:
            self.row["status"] = "parsing"
        elif "UPDATE df.file_versions SET status='failed'" in sql:
            assert args[:2] == (VERSION, self.row["job_id"])
            assert "WHERE id=$1 AND job_id=$2" in sql
            self.row.update(status="failed", error_code=args[2], parsed_at=NOW)
            self._record_details(sql, args[3] if len(args) > 3 else None)
        elif "SET options=$2::jsonb,status='uploaded',job_id=$3" in sql:
            self.row.update(
                options=args[1],
                status="uploaded",
                job_id=args[2],
                job_status="pending",
                error_code="",
                error_details=None,
            )
        elif "UPDATE df.sources SET connectivity_status='ok'" not in sql:
            raise AssertionError(sql)
        return "UPDATE 1"


class ReasonDB:
    def __init__(self, tx: ReasonTx) -> None:
        self.tx = tx

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[ReasonTx]:
        assert tenant == TENANT
        yield self.tx

    @asynccontextmanager
    async def platform(self) -> AsyncIterator[ReasonTx]:
        yield self.tx


def _owned(root: Path, data: bytes) -> Path:
    assert len(data) <= 256
    for relative in (
        f"incoming/{TENANT}",
        f"files/{TENANT}",
        f"tmp/worker/{TENANT}",
        "extensions",
    ):
        (root / relative).mkdir(parents=True)
    original = root / "incoming" / str(TENANT) / f"{VERSION}.upload"
    with original.open("xb") as stream:
        assert stream.write(data) == len(data)
    return original


async def _parse(root: Path, tx: ReasonTx) -> Any:
    registry = Registry()
    task.register(registry, root, root / "extensions")
    entry = registry.get("file_ingest")
    assert entry is not None
    context = JobContext(
        cast(Database, ReasonDB(tx)),
        Job(tx.row["job_id"], TENANT, "file_ingest", VERSION, {"phase": "parse"}, 1, 3, "worker"),
        SYSTEM_CLOCK,
    )
    return await entry.handler(context)


def _service(root: Path, tx: ReasonTx) -> tuple[FileService, Authorize]:
    permission = Authorize()
    return (
        FileService(
            cast(Database, ReasonDB(tx)),
            cast(SourceService, permission),
            root,
            tier=1,
        ),
        permission,
    )


async def _get(root: Path, tx: ReasonTx, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    fs, permission = _service(root, tx)
    app = make_app(routers=[routes.router])

    async def principal(*args: Any) -> Principal:
        return PRINCIPAL

    monkeypatch.setattr(api_routes, "resolve_session", principal)
    monkeypatch.setattr(routes, "_service", lambda request: fs)
    before = len(tx.calls)
    stored = tx.row["error_details"]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://df.test"
    ) as client:
        response = await client.get(f"/api/v1/file-versions/{VERSION}", headers=HEADERS)
    assert response.status_code == 200
    assert len(tx.calls[before:]) == 1
    assert tx.calls[before][1] == (VERSION,)
    assert "FROM df.file_versions WHERE id=$1" in tx.calls[before][0]
    assert permission.calls == [False]
    assert tx.row["error_details"] == stored
    result = response.json()
    assert set(result) == set(VIEW_KEYS)
    assert PRIVATE not in (result["error_details"] or {})
    return cast(dict[str, Any], result)


def _intact(root: Path, original: Path, data: bytes) -> None:
    assert original.read_bytes() == data
    assert list(original.parent.iterdir()) == [original]
    assert list((root / "tmp" / "worker" / str(TENANT)).iterdir()) == []
    assert list((root / "extensions").iterdir()) == []
    assert list((root / "files" / str(TENANT)).iterdir()) == []


@pytest.mark.parametrize("format", (None, "csv"), ids=("first-preview", "known-csv"))
@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_actual_parse_failure_binding_reaches_existing_authorized_get(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, format: str | None
) -> None:
    root = tmp_path.resolve()
    original = _owned(root, WIDTH)
    tx = ReasonTx(WIDTH, format)
    if format == "csv":
        # A semicolon preview of these same bytes can have succeeded before
        # the current comma reparse. A failed reparse retains that metadata.
        tx.row.update(
            encoding="utf-8",
            parsed_at=NOW,
            sheets=json.dumps(
                [
                    {
                        "name": "CSV",
                        "hidden": False,
                        "selected": True,
                        "rows": 1,
                        "cols": 1,
                        "columns": [
                            {"name": "code_amount", "type": "string", "logical_type": "string"}
                        ],
                    }
                ]
            ),
        )
    observed: list[tuple[str, str]] = []
    actual_preview = task._preview

    def observe(*args: Any, **kwargs: Any) -> Any:
        try:
            return actual_preview(*args, **kwargs)
        except FileFailure as exc:
            observed.append((exc.code, exc.limit))
            raise

    monkeypatch.setattr(task, "_preview", observe)
    with pytest.raises(JobFailed, match="file_parse_failed"):
        await _parse(root, tx)
    assert observed == [("file_parse_failed", "inconsistent_columns")]
    failures = [(sql, args) for sql, args in tx.calls if "SET status='failed'" in sql]
    assert len(failures) == 1
    sql, args = failures[0]
    assert args[:3] == (VERSION, JOB, "file_parse_failed")
    assert len(args) == 4
    assert json.loads(args[3]) == {PRIVATE: {"job_id": str(JOB), "reason": "inconsistent_columns"}}
    assert "WHERE id=$1 AND job_id=$2" in sql
    failure_index = tx.calls.index(failures[0])
    assert "SELECT id FROM df.df_jobs" in tx.calls[failure_index - 1][0]
    assert tx.row["format"] == format and tx.row["status"] == "failed"
    fs, permission = _service(root, tx)
    direct = await fs.view(PRINCIPAL, VERSION)
    assert direct["error_details"] == PUBLIC and permission.calls == [False]
    result = await _get(root, tx, monkeypatch)
    assert result["error_code"] == "file_parse_failed"
    assert result["error_details"] == PUBLIC and result["format"] == format
    _intact(root, original, WIDTH)


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_actual_short_record_still_parses_without_csv_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = b"code,amount\n001\n002,2\n"
    root = tmp_path.resolve()
    original = _owned(root, data)
    tx = ReasonTx(data)
    assert await _parse(root, tx) == {"sheet_count": 1, "selected_count": 1}
    result = await _get(root, tx, monkeypatch)
    assert result["status"] == "ready" and result["error_code"] == ""
    assert result["error_details"] is None
    assert result["sheets"][0]["rows"] == 2 and result["sheets"][0]["cols"] == 2
    _intact(root, original, data)


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_other_normal_csv_failure_keeps_existing_detail_without_new_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = b"\n"
    root = tmp_path.resolve()
    original = _owned(root, data)
    tx = ReasonTx(data)
    tx.row["error_details"] = json.dumps({"limit": "columns"})
    with pytest.raises(JobFailed, match="file_parse_failed"):
        await _parse(root, tx)
    result = await _get(root, tx, monkeypatch)
    assert result["status"] == "failed" and result["error_code"] == "file_parse_failed"
    assert result["error_details"] == {"limit": "columns"}
    failures = [args for sql, args in tx.calls if "SET status='failed'" in sql]
    assert len(failures) == 1 and failures[0][:3] == (VERSION, JOB, "file_parse_failed")
    assert len(failures[0]) == 4 and failures[0][3] is None
    _intact(root, original, data)


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_original_reparse_and_next_real_preview_remove_old_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = b"notes\ncode,amount\n001,1\n"
    root = tmp_path.resolve()
    original = _owned(root, data)
    tx = ReasonTx(data)
    with pytest.raises(JobFailed, match="file_parse_failed"):
        await _parse(root, tx)
    assert (await _get(root, tx, monkeypatch))["error_details"] == PUBLIC
    # Model the original executor's ordinary terminal metadata. No executor or
    # PostgreSQL transaction is claimed by this registry-handler test.
    tx.row["job_status"] = "failed"
    fs, permission = _service(root, tx)
    options = UploadOptions(encoding="utf-8", delimiter=",", skip_rows=1)
    assert await fs.reparse(PRINCIPAL, VERSION, options) == NEXT_JOB
    assert permission.calls == [True]
    queued = [args for sql, args in tx.calls if "INSERT INTO df.df_jobs" in sql]
    assert len(queued) == 1 and queued[0][:3] == (TENANT, "file_ingest", VERSION)
    assert json.loads(queued[0][3]) == {"phase": "parse"}
    assert tx.row["options"] == json.dumps(options.json())
    assert tx.row["error_code"] == "" and tx.row["error_details"] is None
    pending = await _get(root, tx, monkeypatch)
    assert pending["status"] == "uploaded" and pending["job_id"] == str(NEXT_JOB)
    assert pending["error_details"] is None
    tx.row["job_status"] = "running"
    assert await _parse(root, tx) == {"sheet_count": 1, "selected_count": 1}
    ready = await _get(root, tx, monkeypatch)
    assert ready["status"] == "ready" and ready["job_id"] == str(NEXT_JOB)
    assert ready["error_code"] == "" and ready["error_details"] is None
    assert ready["sheets"][0]["rows"] == 1
    assert [column["name"] for column in ready["sheets"][0]["columns"]] == ["code", "amount"]
    _intact(root, original, data)


@pytest.mark.parametrize(
    "case",
    (
        "historical",
        "bare-public",
        "other-format",
        "not-failed",
        "other-error",
        "missing-job",
        "different-job",
        "unknown-reason",
        "extra-internal-field",
    ),
)
@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_unbound_or_inapplicable_metadata_has_no_public_csv_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # These are negative projection fixtures only; the positive marker above
    # always comes from the actual worker's recorded bound JSON.
    tx = ReasonTx(WIDTH, "csv")
    tx.row.update(status="failed", error_code="file_parse_failed")
    details: dict[str, Any] = {
        "limit": "columns",
        PRIVATE: {"job_id": str(JOB), "reason": "inconsistent_columns"},
    }
    expected: dict[str, Any] | None = {"limit": "columns"}
    if case == "historical":
        tx.row["error_details"] = None
        expected = None
    else:
        if case == "bare-public":
            details.pop(PRIVATE)
            details.update(PUBLIC)
        elif case == "other-format":
            tx.row["format"] = "xlsx"
        elif case == "not-failed":
            tx.row["status"] = "ready"
        elif case == "other-error":
            tx.row["error_code"] = "file_limits_exceeded"
        elif case == "missing-job":
            tx.row["job_id"] = None
        elif case == "different-job":
            tx.row["job_id"] = NEXT_JOB
        elif case == "unknown-reason":
            details[PRIVATE]["reason"] = "unknown"
        else:
            details[PRIVATE]["future"] = True
        tx.row["error_details"] = json.dumps(details)
    result = await _get(tmp_path.resolve(), tx, monkeypatch)
    assert result["error_details"] == expected
    assert result["status"] == tx.row["status"]
    assert result["error_code"] == tx.row["error_code"]
    assert result["format"] == tx.row["format"]
