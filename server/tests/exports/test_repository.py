"""Unit fault-injection around export admission and atomic file-token boundaries."""

from __future__ import annotations

import asyncio
import hashlib
import io
import threading
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest

from datafoundation.gateway.exports import repository
from datafoundation.gateway.exports.files import Artifact, write_csv
from datafoundation.gateway.registry import TrustedCatalogRegistry
from datafoundation.gateway.rewrite import GatewayError
from datafoundation.gateway.service import QueryService
from datafoundation.policy.decision import PolicyPrincipal
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Database, Tx
from tests.gateway.test_execution_unit import (
    DS,
    GRANT,
    TENANT,
    USER,
    MemoryDB,
    MemoryTx,
    P,
)
from tests.gateway.test_execution_unit import harness as harness


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("07:D-31")
async def test_admission_real_rewrite_and_permissions(
    harness: tuple[QueryService, MemoryTx, TrustedCatalogRegistry],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, tx, registry = harness
    grant = GRANT

    async def policy(*args: Any) -> Snapshot:
        return Snapshot(
            PolicyPrincipal(TENANT, "member", "sql", USER, authz_version=1, policy_version=1),
            (grant,),
            (DS,),
        )

    class Publisher:
        async def refresh(self, tx: Tx, tenant: object, snapshot: Snapshot) -> None:
            assert tenant == TENANT and snapshot.datasets == (DS,)

    monkeypatch.setattr(repository, "load_snapshot_tx", policy)
    monkeypatch.setattr(service, "publisher", Publisher())
    with pytest.raises(GatewayError, match="dataset_export_forbidden"):
        await repository.authorize_query_export(
            service, cast(Tx, tx), P, "SELECT id FROM raw.orders"
        )
    grant = replace(GRANT, actions=frozenset({"discover", "query", "export"}))
    result = await repository.authorize_query_export(
        service, cast(Tx, tx), P, "SELECT id FROM raw.orders"
    )
    assert result.plan.max_rows == 1_000_000 and result.session_id == P.session_id
    assert not registry.runtime.cache.live_leases


class TokenTx(MemoryTx):
    def __init__(self, artifact: Artifact):
        super().__init__()
        self.artifact = artifact
        self.digest: bytes | None = None
        self.deny = False
        self.set_stale_after_consume = False
        self.version = 1
        self.format = "csv"

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "SELECT kind FROM df.exports" in sql:
            return "query"
        return await super().fetchval(sql, *args)

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        if "UPDATE df.exports" not in sql:
            return await super().fetchrow(sql, *args)
        if self.deny:
            return None
        row = dict(
            format=self.format,
            file_path=self.artifact.relative,
            byte_size=self.artifact.bytes,
            file_sha256=self.artifact.sha256,
            download_expires_at=datetime.now(UTC),
        )
        if "downloaded_at=clock_timestamp" in sql:
            if self.digest != args[-2]:
                return None
            self.digest = None
            if self.set_stale_after_consume:
                self.version += 1
        else:
            self.digest = args[-2]
        return row


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("15:V-27")
async def test_token_fault_injection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = write_csv(tmp_path, TENANT, ["a"], [(1,)])
    tx = TokenTx(artifact)
    db = cast(Database, MemoryDB(tx))

    async def policy(*args: Any) -> Snapshot:
        return Snapshot(
            PolicyPrincipal(
                TENANT, "member", "sql", USER, authz_version=1, policy_version=tx.version
            ),
            (GRANT,),
            (DS,),
        )

    monkeypatch.setattr(repository, "load_snapshot_tx", policy)
    eid = uuid4()
    link = await repository.issue_download(db, tmp_path, P, eid)
    assert tx.digest == hashlib.sha256(link.token.encode()).digest()
    with pytest.raises(repository.ExportNotFound):
        await repository.consume_download(db, tmp_path, P, eid, "invalid")
    with pytest.raises(repository.ExportNotFound):
        await repository.consume_download(db, tmp_path, P, eid, "z" * 43)
    with await repository.consume_download(db, tmp_path, P, eid, link.token) as stream:
        assert b"1" in stream.read()
    tx.deny = True
    with pytest.raises(repository.ExportNotFound):
        await repository.issue_download(db, tmp_path, P, eid)
    tx.deny = False
    link = await repository.issue_download(db, tmp_path, P, eid)
    tx.set_stale_after_consume = True
    with pytest.raises(repository.ExportNotFound):
        await repository.consume_download(db, tmp_path, P, eid, link.token)
    tx.active = False
    with pytest.raises(repository.ExportNotFound):
        await repository.issue_download(db, tmp_path, P, eid)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("15:V-27")
async def test_cancel_during_native_file_verification_closes_late_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, released = threading.Event(), threading.Event()
    handle = io.BytesIO(b"synthetic")

    def slow(*args: object) -> io.BytesIO:
        started.set()
        assert released.wait(3)
        return handle

    monkeypatch.setattr(repository, "open_artifact", slow)
    task = asyncio.create_task(repository._verified_handle(tmp_path, TENANT, "x", 1, "x"))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        released.set()
    for _ in range(100):
        if handle.closed:
            break
        await asyncio.sleep(0.01)
    assert handle.closed


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("15:V-27")
async def test_xlsx_token_format_binding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from zipfile import ZipFile

    from datafoundation.gateway.exports.xlsx import write_xlsx

    artifact = write_xlsx(tmp_path, TENANT, ["a"], [(1,)])
    tx = TokenTx(artifact)
    db = cast(Database, MemoryDB(tx))

    async def policy(*args: Any) -> Snapshot:
        return Snapshot(
            PolicyPrincipal(TENANT, "member", "sql", USER, authz_version=1, policy_version=1),
            (GRANT,),
            (DS,),
        )

    monkeypatch.setattr(repository, "load_snapshot_tx", policy)
    eid = uuid4()
    with pytest.raises(repository.ExportNotFound):
        await repository.issue_download(db, tmp_path, P, eid)
    tx.format = "xlsx"
    link = await repository.issue_download(db, tmp_path, P, eid)
    result = await repository.consume_download_file(db, tmp_path, P, eid, link.token)
    assert result.format == "xlsx"
    with result.stream:
        with ZipFile(result.stream) as zip:
            assert "xl/worksheets/sheet1.xml" in zip.namelist()
