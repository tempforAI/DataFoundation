"""One normal owned CSV preview -> page -> recorded queue -> actual worker.

The original service and worker use their existing in-memory metadata fixtures.
The single real enqueue payload is passed unchanged, without a second hand-made
descriptor. This is not a live PostgreSQL, external-upload, or browser test.
"""

from __future__ import annotations

import hashlib
import json
import stat
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import httpx
import pytest

from datafoundation.api import routes as api_routes
from datafoundation.connect.files import routes, task
from datafoundation.connect.files.service import FileService, UploadOptions
from datafoundation.connect.service import SourceService
from datafoundation.engine.factory import SnapshotSpec, open_locked_snapshot
from datafoundation.store import Database
from datafoundation.tenancy.principal import Principal
from tests.connect.test_file_service_unit import (
    JOB,
    PRINCIPAL,
    SOURCE,
    TENANT,
    VERSION,
    Authorize,
    MemoryDB,
    MemoryTx,
)
from tests.connect.test_file_task_unit import RecordingTx, ctx, handler
from tests.support.apptest import make_app

PREVIEW = UUID(int=951)
HEADERS = {"cookie": "__Host-df_session=fixture; __Host-df_csrf=csrf", "x-csrf-token": "csrf"}
DATA = "day,amount\n2026/01/02,1.250\n2026年1月3日,-0.005\n,1234\n".encode()


class ChainWorkerTx(RecordingTx):
    async def fetchrow(self, sql: str, *args: Any) -> Any:
        row = await super().fetchrow(sql, *args)
        if "SELECT f.id FROM" in sql and row is not None:
            assert args[0] == VERSION
            return {"id": VERSION}
        return row


@pytest.mark.req("06:C-30")
@pytest.mark.asyncio
async def test_real_preview_page_queue_payload_reaches_first_worker_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert len(DATA) <= 256
    root = tmp_path.resolve()
    for relative in (
        f"incoming/{TENANT}",
        f"files/{TENANT}",
        f"tmp/worker/{TENANT}",
        "extensions",
    ):
        (root / relative).mkdir(parents=True)
    original = root / "incoming" / str(TENANT) / f"{VERSION}.upload"
    with original.open("xb") as stream:
        assert stream.write(DATA) == len(DATA)
    original_stat = original.stat()
    digest = hashlib.sha256(DATA).hexdigest()
    options = UploadOptions(encoding="utf-8", delimiter=",")
    preview = task._preview(
        root, root / "extensions", TENANT, VERSION, PREVIEW, len(DATA), digest, options
    )
    assert preview[0] == "csv"
    assert preview[3][0]["columns"] == [
        {"name": "day", "type": "date", "logical_type": "date"},
        {"name": "amount", "type": "decimal", "logical_type": "decimal(7,3)"},
    ]
    service_tx = MemoryTx()
    assert service_tx.row is not None
    service_tx.row.update(
        sheets=json.dumps(preview[3]),
        job_id=PREVIEW,
        preview_job=True,
        format=preview[0],
        options=json.dumps(options.json()),
        size_bytes=len(DATA),
        sha256=digest,
    )
    fs = FileService(
        cast(Database, MemoryDB(service_tx)),
        cast(SourceService, Authorize()),
        root,
        tier=1,
    )
    app = make_app(routers=[routes.router])

    async def principal(*args: Any) -> Principal:
        return PRINCIPAL

    async def load(tx: RecordingTx, *args: Any) -> Any:
        return SimpleNamespace(principal=object(), grants=[])

    monkeypatch.setattr(api_routes, "resolve_session", principal)
    monkeypatch.setattr(routes, "_service", lambda request: fs)
    monkeypatch.setattr(task, "load_snapshot_tx", load)
    monkeypatch.setattr(task, "decide_resource", lambda *args: True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://df.test"
    ) as client:
        response = await client.post(
            f"/api/v1/file-versions/{VERSION}/land",
            headers=HEADERS,
            json={
                "expected_preview_job_id": str(PREVIEW),
                "sheets": [
                    {
                        "name": "CSV",
                        "table_name": "selected",
                        "column_overrides": {"day": {"type": "string"}},
                    }
                ],
                "write_mode": "replace",
            },
        )
    assert response.status_code == 202 and response.json() == {"job_id": str(JOB)}
    queued = [args for sql, args in service_tx.calls if "INSERT INTO df.df_jobs" in sql]
    assert len(queued) == 1 and queued[0][:3] == (TENANT, "file_ingest", VERSION)
    assert queued[0][9] == PRINCIPAL.user_id
    actual_payload = json.loads(queued[0][3])
    assert actual_payload["actor_id"] == str(PRINCIPAL.user_id)
    assert actual_payload["selections"][0]["text_override"] == {
        "ordinal": 1,
        "name": "day",
        "logical_type": "date",
    }
    worker_tx = ChainWorkerTx()
    assert worker_tx.row is not None
    worker_tx.row.update(
        source_id=SOURCE,
        status="ready",
        options=service_tx.row["options"],
        size_bytes=len(DATA),
        sha256=digest,
    )
    context = ctx(worker_tx, "land", target=VERSION, extra=actual_payload)
    assert context.job.id == JOB and dict(context.job.payload) == actual_payload
    assert json.dumps(dict(context.job.payload)) == queued[0][3]
    destination = root / "files" / str(TENANT) / str(SOURCE) / str(VERSION) / "selected.parquet"
    assert not destination.parent.exists()
    assert await handler(root)(context) == {"dataset_count": 1, "row_count": 3}
    connection = open_locked_snapshot(SnapshotSpec(root, root / "extensions", TENANT))
    try:
        rows = connection.execute(
            "SELECT day,amount,typeof(day),typeof(amount) FROM read_parquet(?) ORDER BY amount",
            [str(destination)],
        ).fetchall()
    finally:
        connection.close()
    assert rows == [
        ("2026年1月3日", Decimal("-0.005"), "VARCHAR", "DECIMAL(7,3)"),
        ("2026/01/02", Decimal("1.250"), "VARCHAR", "DECIMAL(7,3)"),
        (None, Decimal("1234.000"), "VARCHAR", "DECIMAL(7,3)"),
    ]
    registered = [
        (args[0], *args[2:])
        for sql, args in worker_tx.calls
        if "INSERT INTO df.dataset_columns" in sql
    ]
    assert registered == [
        (TENANT, 1, "day", "string", "VARCHAR", "day"),
        (TENANT, 2, "amount", "decimal(7,3)", "DECIMAL(7,3)", "amount"),
    ]
    datasets = [args for sql, args in worker_tx.calls if "INSERT INTO df.datasets" in sql]
    assert len(datasets) == 1
    assert datasets[0][:2] == (TENANT, "selected")
    assert datasets[0][3:] == (PRINCIPAL.user_id, 3)
    assert json.loads(datasets[0][2]) == {
        "file_version_id": str(VERSION),
        "path": str(destination.relative_to(root)),
    }
    final_stat = original.stat()
    assert (
        final_stat.st_dev,
        final_stat.st_ino,
        final_stat.st_mode,
        final_stat.st_size,
        final_stat.st_mtime_ns,
    ) == (
        original_stat.st_dev,
        original_stat.st_ino,
        original_stat.st_mode,
        original_stat.st_size,
        original_stat.st_mtime_ns,
    )
    assert original.read_bytes() == DATA
    assert list(original.parent.iterdir()) == [original]
    assert stat.S_IMODE(destination.stat().st_mode) == 0o400
    assert list((root / "tmp" / "worker" / str(TENANT)).iterdir()) == []
    assert list((root / "extensions").iterdir()) == []
    assert list((root / "files" / str(TENANT)).rglob("*.parquet")) == [destination]
