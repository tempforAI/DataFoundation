"""Export routes and retention control-plane failures with real file artifacts."""

from __future__ import annotations

import io
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, Request

from datafoundation.api.errors import ApiError
from datafoundation.config import Role, load_settings
from datafoundation.gateway.exports import retention, routes
from datafoundation.gateway.exports.files import Artifact, write_csv
from datafoundation.gateway.exports.jobs import QueuedExport
from datafoundation.gateway.exports.repository import DownloadedFile, DownloadLink, ExportNotFound
from datafoundation.gateway.registry import TrustedCatalogRegistry
from datafoundation.gateway.rewrite import GatewayError
from datafoundation.gateway.service import QueryService
from datafoundation.store import Tx
from tests.gateway.test_execution_unit import TENANT, MemoryDB, MemoryTx, P
from tests.gateway.test_execution_unit import harness as harness
from tests.support.env import base_env


class RouteTx(MemoryTx):
    def __init__(self) -> None:
        super().__init__()
        self.worker = True
        self.row: dict[str, Any] | None = {
            "id": uuid4(),
            "kind": "query",
            "format": "csv",
            "status": "succeeded",
            "error_code": "",
            "file_available": True,
        }

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "df_worker_heartbeats" in sql:
            return self.worker
        if "count(*) FROM df.exports" in sql:
            return 1
        return await super().fetchval(sql, *args)

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        if "FROM df.exports" in sql:
            return self.row
        return await super().fetchrow(sql, *args)

    async def fetch(self, sql: str, *args: Any) -> Any:
        if "FROM df.exports" in sql:
            return [self.row] if self.row else []
        return await super().fetch(sql, *args)


class RouteDB(MemoryDB):
    @asynccontextmanager
    async def platform(self) -> AsyncIterator[MemoryTx]:
        yield self.tx


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("12:12-18")
async def test_export_route_gates_and_stream_cleanup(
    harness: tuple[QueryService, MemoryTx, TrustedCatalogRegistry],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _, _ = harness
    tx = RouteTx()
    app = FastAPI()
    app.state.db = RouteDB(tx)
    app.state.settings = load_settings(base_env(), Role.SERVER)
    req = Request(
        {"type": "http", "app": app, "state": {"principal": P, "request_id": str(uuid4())}}
    )
    body = routes.ExportRequest(kind="query", format="csv", sql="SELECT 1")
    with pytest.raises(ApiError, match="engine_unavailable"):
        await routes.submit(req, body)
    app.state.query_service = service
    tx.worker = False
    with pytest.raises(ApiError, match="worker_required"):
        await routes.submit(req, body)
    tx.worker = True
    app.state.settings = load_settings(base_env(), Role.WORKER)
    with pytest.raises(ApiError, match="worker_required"):
        await routes.submit(req, body)
    app.state.settings = load_settings(base_env(), Role.SERVER)
    assert tx.row is not None
    eid = tx.row["id"]
    deny = False

    async def submit_fake(*args: Any, **kwargs: Any) -> QueuedExport:
        if deny:
            raise GatewayError("dataset_export_forbidden", "denied")
        return QueuedExport(eid, uuid4())

    monkeypatch.setattr(routes, "submit_query_csv", submit_fake)
    assert (await routes.submit(req, body))["id"] == eid
    assert (await routes.list_exports(req))["total"] == 1
    tx.row["error_code"] = "internal_error"
    assert (await routes.export_detail(req, eid))["error"]["code"] == "internal_error"
    deny = True
    with pytest.raises(ApiError, match="dataset_export_forbidden"):
        await routes.submit(req, body)
    tx.row = None
    with pytest.raises(ApiError, match="export_not_found"):
        await routes.export_detail(req, eid)
    linked = False

    async def issue(*args: Any) -> DownloadLink:
        if not linked:
            raise ExportNotFound()
        return DownloadLink("x" * 43, datetime.now(UTC))

    monkeypatch.setattr(routes, "issue_download", issue)
    with pytest.raises(ApiError, match="export_not_found"):
        await routes.download_link(req, eid)
    linked = True
    assert (await routes.download_link(req, eid))["url"].endswith("x" * 43)
    handle = io.BytesIO(b"synthetic")

    async def consume(*args: Any) -> DownloadedFile:
        if args[-1] != "x" * 43:
            raise ExportNotFound()
        return DownloadedFile(handle, "csv")

    monkeypatch.setattr(routes, "consume_download_file", consume)
    for token in (None, "bad"):
        with pytest.raises(ApiError, match="export_not_found"):
            await routes.download(req, eid, token)
    response = await routes.download(req, eid, "x" * 43)
    assert response.headers["cache-control"] == "no-store"
    assert [chunk async for chunk in response.body_iterator] == [b"synthetic"]
    assert handle.closed


class RetentionTx:
    def __init__(self) -> None:
        self.lock = True
        self.active = False
        self.rows: list[dict[str, Any]] = []
        self.refs: list[str] = []
        self.marked: list[UUID] = []

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "pg_try_advisory" in sql:
            return self.lock
        if "SELECT EXISTS" in sql:
            return self.active
        if "extract(epoch" in sql:
            return time.time() - 86400
        if "SELECT count(*) FROM removed" in sql:
            return 2
        if "SELECT count(*) FROM settled" in sql:
            return 0
        raise AssertionError(sql)

    async def fetch(self, sql: str, *args: Any) -> Any:
        if "SELECT id,file_path" in sql:
            return self.rows
        if "SELECT file_path" in sql:
            return [{"file_path": v} for v in self.refs]
        raise AssertionError(sql)

    async def execute(self, sql: str, *args: Any) -> str:
        self.marked.append(args[0])
        return "OK"


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("15:V-27")
async def test_retention_failure_and_safe_orphan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = RetentionTx()
    tx = cast(Tx, rows)
    with pytest.raises(ValueError):
        await retention.cleanup_exports(tx, tmp_path, TENANT, limit=0)
    rows.lock = False
    assert (await retention.cleanup_exports(tx, tmp_path, TENANT))["skipped"] == 1
    rows.lock = True
    old = write_csv(tmp_path, TENANT, ["id"], [(1,)])
    orphan = write_csv(tmp_path, TENANT, ["id"], [(2,)])
    ref = write_csv(tmp_path, TENANT, ["id"], [(3,)])
    ancient = time.time() - 2 * 86400
    for artifact in (orphan, ref):
        os.utime(tmp_path / artifact.relative, (ancient, ancient))
    rows.refs = [ref.relative]

    def as_row(a: Artifact) -> dict[str, Any]:
        return {
            "id": uuid4(),
            "file_path": a.relative,
            "file_sha256": a.sha256,
            "byte_size": a.bytes,
            "row_count": a.rows,
            "truncated": a.truncated,
        }

    rows.rows = [
        as_row(old),
        {"id": uuid4(), "file_path": "invalid", "file_sha256": None, "byte_size": None},
    ]
    rows.active = True
    result = await retention.cleanup_exports(tx, tmp_path, TENANT)
    assert result == {
        "deleted": 1,
        "rows": 2,
        "failed": 1,
        "orphan": 0,
        "reconciled": 0,
        "skipped": 0,
    }
    rows.rows = [as_row(old)]  # already absent: still safe to tombstone
    rows.active = False
    assert (await retention.cleanup_exports(tx, tmp_path, TENANT))["orphan"] == 1
    assert not (tmp_path / orphan.relative).exists()
    assert (tmp_path / ref.relative).exists()
    candidate = retention._scan(tmp_path, TENANT, int(time.time() * 1e9), 5)[0]
    (tmp_path / ref.relative).chmod(0o600)
    assert not retention._unlink_orphan(tmp_path, TENANT, candidate)
    assert retention._scan(tmp_path, uuid4(), int(time.time() * 1e9), 5) == ()
