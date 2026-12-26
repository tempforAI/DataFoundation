from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from datafoundation.connect.files import service
from datafoundation.connect.files.preflight import FileFailure
from datafoundation.connect.files.service import FileService, UploadOptions
from datafoundation.connect.files.snapshot import Selection
from datafoundation.connect.service import SourceService
from datafoundation.store import Database, Tx
from datafoundation.tenancy.principal import Principal

TENANT, USER, SOURCE, VERSION, JOB = (UUID(int=i) for i in range(1, 6))
NOW = datetime(2026, 12, 24, tzinfo=UTC)
PRINCIPAL = Principal(
    TENANT,
    "fixture",
    "active",
    uuid4(),
    USER,
    "Owner",
    "fixture@example.test",
    "owner",
    frozenset(),
    frozenset({"df.source.manage"}),
    None,
    NOW,
)


class MemoryTx:
    def __init__(self) -> None:
        self.worker = True
        self.source: dict[str, Any] | None = {"type": "file", "lifecycle": "enabled"}
        self.quota: dict[str, Any] | None = {"file_quota_bytes": 1000, "file_bytes_used": 0}
        self.job: UUID | None = JOB
        self.row: dict[str, Any] | None = {
            "source_id": SOURCE,
            "status": "ready",
            "job_status": "done",
            "original_deleted_at": None,
            "format": "csv",
            "sheets": "[]",
            "options": "{}",
            "error_details": None,
        }
        self.taken = False
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        if "FROM df.sources" in sql:
            return self.source
        if "FROM df.tenants" in sql:
            return self.quota
        if "FROM df.file_versions" in sql:
            return self.row
        raise AssertionError(sql)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        if "df_worker_heartbeats" in sql:
            return self.worker
        if "INSERT INTO df.df_jobs" in sql:
            return self.job
        if "INSERT INTO df.audit_log" in sql:
            return JOB
        if "FROM df.datasets" in sql:
            return self.taken
        raise AssertionError(sql)

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((sql, args))
        return "OK"


class MemoryDB:
    def __init__(self, tx: MemoryTx) -> None:
        self.tx = tx

    @asynccontextmanager
    async def platform(self) -> AsyncIterator[MemoryTx]:
        yield self.tx

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[MemoryTx]:
        assert tenant == TENANT
        yield self.tx


class Authorize:
    def __init__(self) -> None:
        self.calls: list[bool] = []

    async def _permission(
        self, tx: Tx, principal: Principal, source: UUID, *, manage: bool
    ) -> None:
        assert principal == PRINCIPAL and source == SOURCE
        self.calls.append(manage)


@pytest.fixture
def svc(tmp_path: Path) -> tuple[FileService, MemoryTx, Authorize]:
    (tmp_path / "incoming").mkdir()
    tx, permissions = MemoryTx(), Authorize()
    return (
        FileService(
            cast(Database, MemoryDB(tx)),
            cast(SourceService, permissions),
            tmp_path.resolve(),
            tier=1,
        ),
        tx,
        permissions,
    )


async def stream(*parts: Any) -> AsyncIterator[bytes]:
    for part in parts:
        yield cast(bytes, part)


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_service_recording_upload_view_reparse_land(
    svc: tuple[FileService, MemoryTx, Authorize],
) -> None:
    fs, tx, auth = svc
    await fs.prepare_upload(PRINCIPAL, SOURCE)
    version = await fs.upload(PRINCIPAL, SOURCE, "../x.csv", stream(b"code\n", b"001\n"))
    path = fs.data_dir / "incoming" / str(TENANT) / f"{version}.upload"
    assert path.read_bytes() == b"code\n001\n"
    inserted = next(args for sql, args in tx.calls if "INSERT INTO df.file_versions" in sql)
    assert inserted[0] == version and inserted[3] == "..x.csv" and inserted[4] == 9
    assert all(auth.calls)
    result = await fs.view(PRINCIPAL, VERSION)
    assert result["options"] == {} and result["sheets"] == [] and auth.calls[-1] is False
    assert await fs.reparse(PRINCIPAL, VERSION, UploadOptions()) == JOB
    assert await fs.land(PRINCIPAL, VERSION, (Selection("chosen"),)) == JOB
    phases = [
        json.loads(args[3])["phase"] for sql, args in tx.calls if "INSERT INTO df.df_jobs" in sql
    ]
    assert phases == ["parse", "parse", "land"]
    tx.row = {**cast(dict[str, Any], tx.row), "format": "xlsx", "sheets": '[{"name":"Data"}]'}
    assert await fs.land(PRINCIPAL, VERSION, (Selection("chosen", "Data"),)) == JOB


@pytest.mark.security
@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_service_upload_fail_closed(
    svc: tuple[FileService, MemoryTx, Authorize], monkeypatch: pytest.MonkeyPatch
) -> None:
    fs, tx, _ = svc
    tx.worker = False
    for method in (
        fs.prepare_upload(PRINCIPAL, SOURCE),
        fs.upload(PRINCIPAL, SOURCE, "x", stream(b"x")),
    ):
        with pytest.raises(FileFailure, match="worker_required"):
            await method
    tx.worker = True
    tx.source = {"type": "postgresql", "lifecycle": "enabled"}
    with pytest.raises(FileFailure, match="source_state_invalid"):
        await fs.prepare_upload(PRINCIPAL, SOURCE)
    tx.source = {"type": "file", "lifecycle": "enabled"}
    for parts, category in (((), "file_parse_failed"), ((1,), "file_parse_failed")):
        with pytest.raises(FileFailure, match=category):
            await fs.upload(PRINCIPAL, SOURCE, "x", stream(*parts))
    monkeypatch.setattr(service, "XLSX_MAX", 5)
    with pytest.raises(FileFailure, match="file_too_large"):
        await fs.upload(PRINCIPAL, SOURCE, "x", stream(b"PK\x03\x04", b"xx"))
    tx.quota = {"file_quota_bytes": 1, "file_bytes_used": 0}
    with pytest.raises(FileFailure, match="lake_quota_exceeded"):
        await fs.upload(PRINCIPAL, SOURCE, "x", stream(b"two"))
    tx.quota = {"file_quota_bytes": 1000, "file_bytes_used": 0}
    tx.job = None
    with pytest.raises(FileFailure, match="file_parse_failed"):
        await fs.upload(PRINCIPAL, SOURCE, "x", stream(b"ok"))
    assert not list((fs.data_dir / "incoming" / str(TENANT)).iterdir())
    fs.tier = 2
    for coro in (
        fs.prepare_upload(PRINCIPAL, SOURCE),
        fs.upload(PRINCIPAL, SOURCE, "x", stream(b"x")),
        fs.reparse(PRINCIPAL, VERSION, UploadOptions()),
        fs.land(PRINCIPAL, VERSION, (Selection("x"),)),
    ):
        with pytest.raises(FileFailure, match="file_parse_failed"):
            await coro


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_service_reparse_land_failures(svc: tuple[FileService, MemoryTx, Authorize]) -> None:
    fs, tx, _ = svc
    tx.row = None
    with pytest.raises(FileFailure, match="file_version_not_found"):
        await fs.view(PRINCIPAL, VERSION)
    with pytest.raises(FileFailure, match="file_version_not_found"):
        await fs.reparse(PRINCIPAL, VERSION, UploadOptions())
    with pytest.raises(FileFailure, match="file_version_not_found"):
        await fs.land(PRINCIPAL, VERSION, (Selection("x"),))
    tx.row = {
        "source_id": SOURCE,
        "status": "uploaded",
        "job_status": "pending",
        "original_deleted_at": None,
        "format": "csv",
        "sheets": "[]",
    }
    with pytest.raises(FileFailure, match="file_version_not_ready"):
        await fs.reparse(PRINCIPAL, VERSION, UploadOptions())
    with pytest.raises(FileFailure, match="file_version_not_ready"):
        await fs.land(PRINCIPAL, VERSION, (Selection("x"),))
    tx.row.update(status="ready", job_status="done")
    for sels in (
        (),
        (Selection("DF"),),
        (Selection("x"), Selection("x")),
        (Selection("x", "unknown"),),
    ):
        with pytest.raises(FileFailure, match="file_parse_failed"):
            await fs.land(PRINCIPAL, VERSION, sels)
    tx.row.update(format="xlsx", sheets='[{"name":"Data"}]')
    with pytest.raises(FileFailure, match="file_parse_failed"):
        await fs.land(PRINCIPAL, VERSION, (Selection("x", "wrong"),))
    tx.taken = True
    with pytest.raises(FileFailure, match="dataset_name_taken"):
        await fs.land(PRINCIPAL, VERSION, (Selection("x", "Data"),))
    tx.taken = False
    tx.job = None
    with pytest.raises(FileFailure, match="file_parse_failed"):
        await fs.land(PRINCIPAL, VERSION, (Selection("x", "Data"),))
    with pytest.raises(FileFailure, match="file_parse_failed"):
        await fs.reparse(PRINCIPAL, VERSION, UploadOptions())
    with pytest.raises(FileFailure):
        UploadOptions(delimiter="invalid")
