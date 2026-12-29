from __future__ import annotations

import hashlib
import json
import zipfile
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import duckdb
import pytest

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.connect.files import task
from datafoundation.connect.files.preflight import FileFailure
from datafoundation.connect.files.service import UploadOptions
from datafoundation.engine.factory import SnapshotSpec, open_locked_snapshot
from datafoundation.jobs.errors import JobFailed, JobNotNeeded, LeaseLost
from datafoundation.jobs.queue import Job
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.policy.decision import PolicyError
from datafoundation.store import Database

TENANT, SOURCE, VERSION, ACTOR, JOB = (UUID(int=i) for i in range(1, 6))
DATA = b"code,amount\n001,1.25\n002,2\n"


class RecordingTx:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.lease = True
        self.current = True
        self.feature = True
        self.actor_allowed = True
        self.taken = False
        self.insert = True
        self.references = False
        self.quota: dict[str, Any] | None = {"file_quota_bytes": 1000000, "file_bytes_used": 0}
        self.final_quota: dict[str, Any] | None = self.quota
        self.row: dict[str, Any] | None = {
            "source_id": SOURCE,
            "status": "uploaded",
            "format": "csv",
            "lifecycle": "enabled",
            "type": "file",
            "size_bytes": len(DATA),
            "sha256": hashlib.sha256(DATA).hexdigest(),
            "original_deleted_at": None,
            "options": json.dumps(UploadOptions().json()),
        }

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        if "FROM df.tenants" in sql:
            return self.final_quota if "FOR UPDATE" in sql else self.quota
        if "SELECT f.id FROM" in sql:
            return {"id": VERSION} if self.current else None
        if "FROM df.file_versions" in sql:
            return self.row
        raise AssertionError(sql)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        if "FROM df.df_jobs" in sql:
            return JOB if self.lease else None
        if "UPDATE df.file_versions" in sql:
            return VERSION if self.current else None
        if "FROM df.org_members" in sql:
            return self.feature
        if "SELECT clock_timestamp()" == sql:
            return datetime(2026, 12, 24, tzinfo=UTC)
        if "physical->>" in sql:
            return self.references
        if "FROM df.datasets" in sql:
            return self.taken
        if "INSERT INTO df.datasets" in sql:
            return uuid4() if self.insert else None
        raise AssertionError(sql)

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((sql, args))
        return "OK"


class RecordingDB:
    def __init__(self, tx: RecordingTx) -> None:
        self.tx = tx

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[RecordingTx]:
        assert tenant == TENANT
        yield self.tx


def ctx(
    tx: RecordingTx,
    phase: str,
    *,
    target: UUID | None = VERSION,
    extra: dict[str, Any] | None = None,
) -> JobContext:
    payload: dict[str, Any] = {"phase": phase}
    if phase == "land":
        payload.update(actor_id=str(ACTOR), selections=[{"name": "selected", "sheet": None}])
    payload.update(extra or {})
    return JobContext(
        cast(Database, RecordingDB(tx)),
        Job(JOB, TENANT, "file_ingest", target, payload, 1, 3, "worker"),
        SYSTEM_CLOCK,
    )


@pytest.fixture
def root(tmp_path: Path) -> Path:
    for rel in (f"incoming/{TENANT}", f"files/{TENANT}", f"tmp/worker/{TENANT}", "extensions"):
        (tmp_path / rel).mkdir(parents=True)
    (tmp_path / "incoming" / str(TENANT) / f"{VERSION}.upload").write_bytes(DATA)
    return tmp_path.resolve()


def handler(root: Path) -> Any:
    registry = Registry()
    task.register(registry, root, root / "extensions")
    entry = registry.get("file_ingest")
    assert entry
    return entry.handler


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_parse_job_actual_local_preview_and_failures(root: Path) -> None:
    tx = RecordingTx()
    entry = handler(root)
    assert await entry(ctx(tx, "parse")) == {"sheet_count": 1, "selected_count": 1}
    assert any("status='ready'" in sql for sql, _ in tx.calls)
    with pytest.raises(JobFailed):
        await entry(ctx(tx, "unknown"))
    tx.lease = False
    with pytest.raises(LeaseLost):
        await entry(ctx(tx, "parse"))
    tx.lease = True
    old = tx.row
    tx.row = None
    with pytest.raises(JobNotNeeded):
        await entry(ctx(tx, "parse"))
    tx.row = old
    assert old is not None
    old["status"] = "ready"
    with pytest.raises(JobNotNeeded):
        await entry(ctx(tx, "parse"))
    old["status"] = "uploaded"
    old["sha256"] = "0" * 64
    with pytest.raises(JobFailed, match="file_parse_failed"):
        await entry(ctx(tx, "parse"))
    assert any("status='failed'" in sql for sql, _ in tx.calls)
    old["sha256"] = hashlib.sha256(DATA).hexdigest()
    tx.current = False
    with pytest.raises(JobNotNeeded):
        await entry(ctx(tx, "parse"))


@pytest.mark.security
@pytest.mark.req("06:C-30")
def test_preview_options_and_recorded_xlsx_rows(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = root / "incoming" / str(TENANT) / f"{VERSION}.upload"
    args = (root, root / "extensions", TENANT, VERSION)
    digest = hashlib.sha256(DATA).hexdigest()
    with pytest.raises(FileFailure, match="file_type_unsupported"):
        task._preview(*args, uuid4(), len(DATA), digest, UploadOptions(format_hint="xlsx"))
    with pytest.raises(FileFailure, match="file_parse_failed"):
        task._preview(*args, uuid4(), len(DATA), digest, UploadOptions(sheets=("Data",)))
    original.unlink()
    with pytest.raises(FileFailure):
        task._preview(*args, uuid4(), len(DATA), digest, UploadOptions())
    xml = (
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheets><sheet name="Data"/><sheet name="Hidden" state="hidden"/></sheets></workbook>'
    )
    with zipfile.ZipFile(original, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("xl/workbook.xml", xml)
    content = original.read_bytes()

    @contextmanager
    def fixture_engine(spec: SnapshotSpec) -> Iterator[Any]:
        spill = root / "tmp" / "worker" / str(TENANT) / str(spec.job_id)
        spill.mkdir()
        yield object()

    def rows(con: duckdb.DuckDBPyConnection, path: Path, sheet: str) -> Iterator[list[str]]:
        assert path.is_file() and sheet in {"Data", "Hidden"}
        yield ["code", "amount"]
        yield ["001", "1"]

    monkeypatch.setattr(task, "worker_snapshot", fixture_engine)
    monkeypatch.setattr(task, "_excel_rows", rows)
    info = task._preview(
        *args, uuid4(), len(content), hashlib.sha256(content).hexdigest(), UploadOptions()
    )
    assert [s["selected"] for s in info[3]] == [True, False]
    info = task._preview(
        *args,
        uuid4(),
        len(content),
        hashlib.sha256(content).hexdigest(),
        UploadOptions(sheets=("Hidden",)),
    )
    assert [s["selected"] for s in info[3]] == [False, True]


@pytest.fixture
def policy(monkeypatch: pytest.MonkeyPatch) -> None:
    async def load(tx: RecordingTx, *args: Any) -> Any:
        if not tx.actor_allowed:
            raise PolicyError("fixture")
        return SimpleNamespace(principal=object(), grants=[])

    monkeypatch.setattr(task, "load_snapshot_tx", load)
    monkeypatch.setattr(task, "decide_resource", lambda *args: True)


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_land_recorded_metadata_and_real_parquet(root: Path, policy: None) -> None:
    tx = RecordingTx()
    assert tx.row is not None
    tx.row["status"] = "ready"
    result = await handler(root)(ctx(tx, "land"))
    assert result == {"dataset_count": 1, "row_count": 2}
    dest = root / "files" / str(TENANT) / str(SOURCE) / str(VERSION) / "selected.parquet"
    assert dest.read_bytes()[:4] == b"PAR1"
    assert any("INSERT INTO df.dataset_columns" in sql for sql, _ in tx.calls)


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_land_observed_decimal_precision_and_metadata(root: Path, policy: None) -> None:
    data = b"code,amount\n001,1234\n002,1.250\n003,-0.005\n"
    raw = root / "incoming" / str(TENANT) / f"{VERSION}.upload"
    raw.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()

    info = task._preview(
        root, root / "extensions", TENANT, VERSION, uuid4(), len(data), digest, UploadOptions()
    )
    assert info[3][0]["columns"] == [
        {"name": "code", "type": "string", "logical_type": "string"},
        {"name": "amount", "type": "decimal", "logical_type": "decimal(7,3)"},
    ]

    tx = RecordingTx()
    assert tx.row is not None
    tx.row.update(status="ready", size_bytes=len(data), sha256=digest)
    assert await handler(root)(ctx(tx, "land")) == {"dataset_count": 1, "row_count": 3}

    dest = root / "files" / str(TENANT) / str(SOURCE) / str(VERSION) / "selected.parquet"
    con = open_locked_snapshot(SnapshotSpec(root, root / "extensions", TENANT))
    try:
        rows = con.execute(
            "SELECT code,amount,typeof(amount) FROM read_parquet(?) ORDER BY code", [str(dest)]
        ).fetchall()
    finally:
        con.close()
    assert rows == [
        ("001", Decimal("1234.000"), "DECIMAL(7,3)"),
        ("002", Decimal("1.250"), "DECIMAL(7,3)"),
        ("003", Decimal("-0.005"), "DECIMAL(7,3)"),
    ]
    registered = [
        (args[0], *args[2:]) for sql, args in tx.calls if "INSERT INTO df.dataset_columns" in sql
    ]
    assert registered == [
        (TENANT, 1, "code", "string", "VARCHAR", "code"),
        (TENANT, 2, "amount", "decimal(7,3)", "DECIMAL(7,3)", "amount"),
    ]


@pytest.mark.req("06:C-30")
def test_preview_recorded_xlsx_logical_types(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = root / "incoming" / str(TENANT) / f"{VERSION}.upload"
    xml = (
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheets><sheet name="Data"/></sheets></workbook>'
    )
    with zipfile.ZipFile(original, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("xl/workbook.xml", xml)
    content = original.read_bytes()

    @contextmanager
    def fixture_engine(spec: SnapshotSpec) -> Iterator[Any]:
        spill = root / "tmp" / "worker" / str(TENANT) / str(spec.job_id)
        spill.mkdir()
        yield object()

    def rows(con: duckdb.DuckDBPyConnection, path: Path, sheet: str) -> Iterator[list[str]]:
        assert path.is_file() and sheet == "Data"
        yield ["code", "amount"]
        yield ["001", "1234"]
        yield ["002", "1.250"]
        yield ["003", "-0.005"]

    # Recorded native row projection exercises the normal XLSX preview branch.
    # This fixture does not claim to load or validate the Excel extension.
    monkeypatch.setattr(task, "worker_snapshot", fixture_engine)
    monkeypatch.setattr(task, "_excel_rows", rows)
    info = task._preview(
        root,
        root / "extensions",
        TENANT,
        VERSION,
        uuid4(),
        len(content),
        hashlib.sha256(content).hexdigest(),
        UploadOptions(),
    )
    assert info[0] == "xlsx"
    assert info[3] == [
        {
            "name": "Data",
            "hidden": False,
            "selected": True,
            "rows": 3,
            "cols": 2,
            "columns": [
                {"name": "code", "type": "string", "logical_type": "string"},
                {"name": "amount", "type": "decimal", "logical_type": "decimal(7,3)"},
            ],
        }
    ]


@pytest.mark.security
@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_land_denials_and_cleanup(root: Path, policy: None) -> None:
    tx = RecordingTx()
    entry = handler(root)
    with pytest.raises(JobFailed):
        await entry(ctx(tx, "land", target=None))
    with pytest.raises(JobFailed):
        await entry(ctx(tx, "land", extra={"actor_id": "bad"}))
    with pytest.raises(JobNotNeeded):
        await entry(ctx(tx, "land"))
    assert tx.row is not None
    tx.row["status"] = "ready"
    tx.feature = False
    with pytest.raises(JobNotNeeded, match="permission_denied"):
        await entry(ctx(tx, "land"))
    tx.feature = True
    tx.actor_allowed = False
    with pytest.raises(JobNotNeeded, match="permission_denied"):
        await entry(ctx(tx, "land"))
    tx.actor_allowed = True
    tx.taken = True
    with pytest.raises(JobFailed, match="dataset_name_taken"):
        await entry(ctx(tx, "land"))
    tx.taken = False
    tx.quota = None
    with pytest.raises(JobNotNeeded):
        await entry(ctx(tx, "land"))
    tx.quota = {"file_quota_bytes": 1, "file_bytes_used": 1}
    with pytest.raises(JobFailed, match="lake_quota_exceeded"):
        await entry(ctx(tx, "land"))
    tx.quota = {"file_quota_bytes": 1000000, "file_bytes_used": 0}
    tx.final_quota = {"file_quota_bytes": 1, "file_bytes_used": 0}
    with pytest.raises(JobFailed, match="lake_quota_exceeded"):
        await entry(ctx(tx, "land"))
    dest = root / "files" / str(TENANT) / str(SOURCE) / str(VERSION)
    assert not dest.exists()
    tx.final_quota = tx.quota
    tx.insert = False
    with pytest.raises(JobFailed, match="dataset_name_taken"):
        await entry(ctx(tx, "land"))
    assert not dest.exists()
    tx.insert = True
    tx.current = False
    with pytest.raises(JobNotNeeded):
        await entry(ctx(tx, "land"))
    assert not dest.exists()
