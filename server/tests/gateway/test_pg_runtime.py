"""Metadata-only registry and cancellation orchestration failure injection."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest

from datafoundation.config import Settings
from datafoundation.connect.postgres_guard import SourceGuard, guarded_relation
from datafoundation.engine.async_query import QueryContext
from datafoundation.engine.federated import FederatedRuntime, FederatedSlot
from datafoundation.engine.query import QueryCanceled, QueryRows
from datafoundation.gateway import pg_execution
from datafoundation.gateway.pg_publisher import collect_postgres_entries
from datafoundation.gateway.registry import MountedCatalog, MountedDataset, PostgresBinding
from datafoundation.gateway.rewrite import CatalogEntry, GatewayError, Rewritten
from datafoundation.policy.decision import DatasetSpec, PolicyPrincipal
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Database, Tx
from tests.connect.test_postgres_attach import (
    BATCH,
    BOUND,
    CONFIG,
    DATASET,
    SETTINGS,
)
from tests.connect.test_postgres_guard import Conn, mount
from tests.connect.test_service_unit import NOW, SOURCE, TENANT

DS = DatasetSpec(TENANT, DATASET, "sales", "orders", "federated", ())
SNAP = Snapshot(PolicyPrincipal(TENANT, "member", "sql", uuid4()), (), (DS,))
BINDING = PostgresBinding(TENANT, SOURCE, DATASET, 1, BOUND)
PLAN = Rewritten("SELECT 1", 1, ("sales.orders",), {}, ())


class TxRows:
    def __init__(self) -> None:
        self.physical = {
            "schema": "public",
            "table": "orders",
            "config_version": 1,
            "discovery_id": str(BATCH),
            "native_identity": BOUND.json(),
        }
        self.row = {
            "id": DATASET,
            "updated_at": NOW,
            "physical": json.dumps(self.physical),
            "required_filters": [],
            "row_estimate": 2,
            "source": SOURCE,
            "key": "sales",
            "config": CONFIG.model_dump_json(),
            "config_version": 1,
            "credential_version": 1,
            "source_stamp": NOW,
            "latest": BATCH,
            "native_identity": json.dumps(BOUND.json()),
        }
        self.rows = [self.row]

    async def fetch(self, sql: str, *args: Any) -> Any:
        assert args == (TENANT,)
        return self.rows


@pytest.mark.asyncio
async def test_metadata_only_catalog_filters_generation_and_physical_identity() -> None:
    tx = TxRows()
    entries, fingerprints = await collect_postgres_entries(cast(Tx, tx), TENANT, SNAP, SETTINGS)
    entry = entries["sales.orders"]
    assert entry.postgres == BINDING and entry.file is None
    assert entry.entry.physical == guarded_relation(DATASET)
    assert fingerprints and "synthetic" not in repr(entry)
    assert pg_execution.single_postgres(MountedCatalog(1, entries), PLAN) == BINDING
    file = MountedDataset(CatalogEntry(DS, ("memory", "main", "orders")), NOW)
    mixed = {**entries, "raw.orders": file}
    with pytest.raises(GatewayError):
        pg_execution.single_postgres(
            MountedCatalog(1, mixed), replace(PLAN, datasets=("sales.orders", "raw.orders"))
        )
    assert (
        pg_execution.single_postgres(
            MountedCatalog(1, mixed), replace(PLAN, datasets=("raw.orders",))
        )
        is None
    )
    for physical in (
        {},
        dict(tx.physical, config_version=2),
        dict(tx.physical, native_identity=None),
    ):
        tx.row["physical"] = json.dumps(physical)
        assert await collect_postgres_entries(cast(Tx, tx), TENANT, SNAP, SETTINGS) == ({}, [])
    tx.row["physical"] = json.dumps(tx.physical)
    tx.row["native_identity"] = json.dumps(dict(BOUND.json(), relation_oid=999))
    assert await collect_postgres_entries(cast(Tx, tx), TENANT, SNAP, SETTINGS) == ({}, [])
    tx.rows = [tx.row] * 2001
    with pytest.raises(GatewayError):
        await collect_postgres_entries(cast(Tx, tx), TENANT, SNAP, SETTINGS)
    with pytest.raises(GatewayError):
        await collect_postgres_entries(cast(Tx, tx), uuid4(), SNAP, SETTINGS)
    saas = Settings(SETTINGS.role, {**SETTINGS.values, "DF_DEPLOY_MODE": "saas"})
    assert await collect_postgres_entries(cast(Tx, tx), TENANT, SNAP, saas) == ({}, [])


@pytest.mark.asyncio
async def test_prepare_cancel_race_releases_guard_without_native_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = cast(Database, object())
    canceled = asyncio.Event()
    runtime = FederatedRuntime(tmp_path, tmp_path)
    ctx = QueryContext(TENANT, 1, uuid4())
    entered = asyncio.Event()
    exited = asyncio.Event()

    async def blocked(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        try:
            await asyncio.Future()
        finally:
            exited.set()

    monkeypatch.setattr(pg_execution, "prepare_guarded", blocked)

    def forbidden(*args: Any) -> None:
        raise AssertionError("canceled preflight must not start native")

    pending = asyncio.create_task(
        pg_execution.run_postgres(
            db,
            SETTINGS,
            runtime,
            BINDING,
            ctx,
            PLAN,
            canceled=canceled,
            on_engine=forbidden,
            timeout_s=2,
            max_bytes=100,
        )
    )
    await entered.wait()
    canceled.set()
    with pytest.raises(QueryCanceled):
        await pending
    assert exited.is_set()
    canceled.clear()
    conn = Conn()
    source = SourceGuard(conn, conn.tr, 321)
    receipt = mount(guard=source, effective_timeout_ms=2000)

    async def race(*args: Any, **kwargs: Any) -> Any:
        canceled.set()
        return receipt

    monkeypatch.setattr(pg_execution, "prepare_guarded", race)
    with pytest.raises(QueryCanceled):
        await pg_execution.run_postgres(
            db,
            SETTINGS,
            runtime,
            BINDING,
            ctx,
            PLAN,
            canceled=canceled,
            on_engine=forbidden,
            timeout_s=2,
            max_bytes=100,
        )
    assert source.closed and receipt._password._secret is None
    assert await asyncio.to_thread(runtime.close)


@pytest.mark.asyncio
async def test_successful_or_failed_final_guard_keeps_cleanup_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = cast(Database, object())
    canceled = asyncio.Event()
    runtime = FederatedRuntime(tmp_path, tmp_path)
    ctx = QueryContext(TENANT, 1, uuid4())
    conn = Conn()
    source = SourceGuard(conn, conn.tr, 321)
    receipt = mount(guard=source, effective_timeout_ms=2000)

    class FakeEngine:
        async def query(self, *args: Any, **kwargs: Any) -> QueryRows:
            assert kwargs["timeout_s"] == 2 and kwargs["max_bytes"] == 100
            return QueryRows(("id",), ((1,),), False)

    engine = FakeEngine()

    async def prepare(*args: Any, **kwargs: Any) -> Any:
        return receipt

    async def verify(*args: Any) -> None:
        assert not source.closed

    def start(self: FederatedSlot, prepared: Any) -> Any:
        assert self.owns_guard(prepared.guard)
        prepared.discard()
        return engine

    monkeypatch.setattr(pg_execution, "prepare_guarded", prepare)
    monkeypatch.setattr(pg_execution, "verify_guarded_current", verify)
    monkeypatch.setattr(FederatedSlot, "start", start)
    seen: list[Any] = []
    result, actual = await pg_execution.run_postgres(
        db,
        SETTINGS,
        runtime,
        BINDING,
        ctx,
        PLAN,
        canceled=canceled,
        on_engine=seen.append,
        timeout_s=2,
        max_bytes=100,
    )
    assert result.rows == ((1,),) and actual is receipt and seen == [engine] and source.closed
    assert await asyncio.to_thread(runtime.close)


@pytest.mark.asyncio
async def test_guard_final_recheck_failure_still_releases_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datafoundation.connect.postgres_attach import AttachUnavailable

    db = cast(Database, object())
    canceled = asyncio.Event()
    runtime = FederatedRuntime(tmp_path, tmp_path)
    ctx = QueryContext(TENANT, 1, uuid4())
    conn = Conn()
    source = SourceGuard(conn, conn.tr, 321)
    receipt = mount(guard=source, effective_timeout_ms=2000)

    class FakeEngine:
        async def query(self, *args: Any, **kwargs: Any) -> QueryRows:
            return QueryRows(("id",), ((1,),), False)

    async def prepare(*args: Any, **kwargs: Any) -> Any:
        return receipt

    async def deny(*args: Any) -> None:
        raise AttachUnavailable()

    def start(self: FederatedSlot, prepared: Any) -> Any:
        assert self.owns_guard(prepared.guard)
        prepared.discard()
        return FakeEngine()

    monkeypatch.setattr(pg_execution, "prepare_guarded", prepare)
    monkeypatch.setattr(pg_execution, "verify_guarded_current", deny)
    monkeypatch.setattr(FederatedSlot, "start", start)
    with pytest.raises(AttachUnavailable):
        await pg_execution.run_postgres(
            db,
            SETTINGS,
            runtime,
            BINDING,
            ctx,
            PLAN,
            canceled=canceled,
            on_engine=lambda _: None,
            timeout_s=2,
            max_bytes=100,
        )
    assert source.closed and receipt._password._secret is None
    assert await asyncio.to_thread(runtime.close)


def test_forked_slot_rejects_before_inherited_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from datafoundation.engine.factory import EngineUnavailable

    runtime = FederatedRuntime(tmp_path, tmp_path)
    ctx = QueryContext(TENANT, 1, uuid4())
    slot = runtime.claim(ctx)
    source = SourceGuard(Conn(), Conn().tr, 321)
    original = os.getpid()
    with monkeypatch.context() as patch:
        patch.setattr(os, "getpid", lambda: original + 1)
        for call in (
            lambda: runtime.claim(ctx),
            slot.finish,
            lambda: slot.released,
            lambda: slot.owns_guard(source),
            lambda: slot.adopt_guard(source),
        ):
            with pytest.raises(EngineUnavailable):
                call()
    assert runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown", [False, True])
async def test_cancel_after_unreturned_preflight_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shutdown: bool
) -> None:
    db = cast(Database, object())
    canceled = asyncio.Event()
    runtime = FederatedRuntime(tmp_path, tmp_path)
    ctx = QueryContext(TENANT, 1, uuid4())
    conn = Conn()
    source = SourceGuard(conn, conn.tr, 321)
    receipt = mount(guard=source, effective_timeout_ms=2000)
    entered = asyncio.Event()

    async def late_receipt(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            # Model cancellation concurrently with a completed preflight.
            return receipt

    monkeypatch.setattr(pg_execution, "prepare_guarded", late_receipt)
    pending = asyncio.create_task(
        pg_execution.run_postgres(
            db,
            SETTINGS,
            runtime,
            BINDING,
            ctx,
            PLAN,
            canceled=canceled,
            on_engine=lambda _: None,
            timeout_s=2,
            max_bytes=100,
        )
    )
    await entered.wait()
    if shutdown:
        assert runtime.close(0)
    canceled.set()
    with pytest.raises(QueryCanceled):
        await pending
    assert source.closed and receipt._password._secret is None
    assert await asyncio.to_thread(runtime.close)


@pytest.mark.asyncio
async def test_reject_wrong_binding_and_cleanup_timeout_no_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datafoundation.connect.postgres_attach import AttachUnavailable
    from datafoundation.engine.factory import EngineUnavailable

    db = cast(Database, object())
    canceled = asyncio.Event()
    runtime = FederatedRuntime(tmp_path, tmp_path)
    ctx = QueryContext(TENANT, 1, uuid4())
    with pytest.raises(AttachUnavailable):
        await pg_execution.run_postgres(
            db,
            SETTINGS,
            runtime,
            BINDING,
            QueryContext(uuid4(), 1, uuid4()),
            PLAN,
            canceled=canceled,
            on_engine=lambda _: None,
            timeout_s=2,
            max_bytes=100,
        )
    canceled.set()
    with pytest.raises(QueryCanceled):
        await pg_execution.run_postgres(
            db,
            SETTINGS,
            runtime,
            BINDING,
            ctx,
            PLAN,
            canceled=canceled,
            on_engine=lambda _: None,
            timeout_s=2,
            max_bytes=100,
        )
    canceled.clear()
    receipt = mount()

    async def prepare(*args: Any, **kwargs: Any) -> Any:
        return receipt

    monkeypatch.setattr(pg_execution, "prepare_guarded", prepare)
    with pytest.raises(AttachUnavailable):
        await pg_execution.run_postgres(
            db,
            SETTINGS,
            runtime,
            BINDING,
            ctx,
            PLAN,
            canceled=canceled,
            on_engine=lambda _: None,
            timeout_s=2,
            max_bytes=100,
        )
    assert receipt._password._secret is None
    conn = Conn()
    source = SourceGuard(conn, conn.tr, 321)
    receipt = mount(guard=source, effective_timeout_ms=2000)

    class FakeEngine:
        async def query(self, *args: Any, **kwargs: Any) -> QueryRows:
            return QueryRows(("id",), ((1,),), False)

    def start(self: FederatedSlot, prepared: Any) -> Any:
        prepared.discard()
        return FakeEngine()

    async def verified(*args: Any) -> None:
        pass

    real_finish = FederatedSlot.finish_async

    async def timeout_after_close(self: FederatedSlot, *args: Any, **kwargs: Any) -> bool:
        assert await real_finish(self, *args, **kwargs)
        return False

    monkeypatch.setattr(FederatedSlot, "start", start)
    monkeypatch.setattr(FederatedSlot, "finish_async", timeout_after_close)
    monkeypatch.setattr(pg_execution, "verify_guarded_current", verified)
    with pytest.raises(EngineUnavailable):
        await pg_execution.run_postgres(
            db,
            SETTINGS,
            runtime,
            BINDING,
            ctx,
            PLAN,
            canceled=canceled,
            on_engine=lambda _: None,
            timeout_s=2,
            max_bytes=100,
        )
    assert source.closed and receipt._password._secret is None
    assert await asyncio.to_thread(runtime.close)


@pytest.fixture(autouse=True)
def synthetic_plaintext_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    from datafoundation.connect import postgres_tls

    monkeypatch.setattr(
        postgres_tls, "federated_tls_supported", lambda config: config.sslmode == "disable"
    )
