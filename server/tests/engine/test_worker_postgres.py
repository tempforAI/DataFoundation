"""Control-plane-only tests of worker PG slot and cancellation accounting."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest

from datafoundation.config import Role, load_settings
from datafoundation.connect.native_identity import DatabaseIdentity, RelationIdentity
from datafoundation.engine import worker_postgres as pg
from datafoundation.engine.factory import EngineUnavailable, SnapshotSpec
from tests.support.env import base_env


def test_worker_pg_actual_configuration_bound(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tenant = uuid4()
    settings = load_settings(
        base_env(DF_TIER="2", DF_WORKER_CONCURRENCY="1", DF_ENGINE_MEMORY_BUDGET="1024MiB"),
        Role.WORKER,
        phase=2,
    )
    # Test-only isolated spill root; production settings retain fixed DATA_DIR.
    settings = replace(settings, values={**settings.values, "DF_DATA_DIR": str(tmp_path)})
    identity = RelationIdentity(DatabaseIdentity("123456789", 42), 43).bind(1)
    locator = pg.WorkerPostgresLocator(tenant, uuid4(), uuid4(), 1, identity)
    spec = SnapshotSpec(
        tmp_path,
        tmp_path,
        tenant,
        role="worker",
        job_id=uuid4(),
        preload=("postgres",),
        memory_mib=512,
        threads=2,
    )
    monkeypatch.setattr(pg, "measured_memory_limit_bytes", lambda: None)
    with pytest.raises(EngineUnavailable):
        pg._validate(settings, spec, locator, 10)
    monkeypatch.setattr(pg, "measured_memory_limit_bytes", lambda: 2048 * 1024 * 1024)
    pg._validate(settings, spec, locator, 10)
    for changed in (
        replace(spec, tenant_id=uuid4()),
        replace(spec, role="server"),
        replace(spec, memory_mib=1024),
        replace(spec, preload=("ducklake", "postgres")),
        replace(spec, temp_quota_mib=4096),
    ):
        with pytest.raises(EngineUnavailable):
            pg._validate(settings, changed, locator, 10)
    with pytest.raises(EngineUnavailable):
        pg._validate(settings, spec, replace(locator, config_version=2), 10)
    monkeypatch.setattr(pg, "measured_memory_limit_bytes", lambda: 1024 * 1024 * 1024)
    with pytest.raises(EngineUnavailable):
        pg._validate(settings, spec, locator, 10)


@pytest.mark.asyncio
async def test_settled_wait_owns_late_completion() -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def operation() -> int:
        entered.set()
        await release.wait()
        return 42

    pending = asyncio.create_task(pg._settled(operation()))
    await entered.wait()
    pending.cancel()
    await asyncio.sleep(0)
    pending.cancel()
    await asyncio.sleep(0)
    assert not pending.done()
    release.set()
    assert await pending == (42, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_close", [False, True])
async def test_native_close_owns_guard_and_reservation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fail_close: bool
) -> None:
    """Fault injection specifically tests orchestration, not native PG proof."""
    import threading
    from contextlib import contextmanager
    from types import SimpleNamespace
    from typing import cast

    from datafoundation.store import Database

    settings = load_settings(base_env(DF_TIER="2"), Role.WORKER, phase=2)
    tenant = uuid4()
    identity = RelationIdentity(DatabaseIdentity("123456789", 42), 43).bind(1)
    locator = pg.WorkerPostgresLocator(tenant, uuid4(), uuid4(), 1, identity)
    spec = SnapshotSpec(
        tmp_path, tmp_path, tenant, role="worker", job_id=uuid4(), preload=("postgres",)
    )
    slot = threading.Lock()
    quarantine: list[object] = []
    entered, release = threading.Event(), threading.Event()
    body_entered = asyncio.Event()
    guard = SimpleNamespace(closed=False)
    counts = {"prepare": 0, "verify": 0, "close": 0}

    async def guard_close() -> None:
        counts["close"] += 1
        guard.closed = True

    guard.close = guard_close
    binding = SimpleNamespace(
        native_identity=identity, config=SimpleNamespace(sslmode="verify-full")
    )
    prepared = SimpleNamespace(binding=binding, guard=guard, discard=lambda: None)

    async def binding_fn(*_args: object) -> tuple[object, None, None]:
        return binding, None, None

    async def prepare_fn(*_args: object, **_kwargs: object) -> object:
        counts["prepare"] += 1
        return prepared

    async def verify_fn(*_args: object) -> None:
        counts["verify"] += 1

    @contextmanager
    def native(*_args: object, **_kwargs: object) -> Iterator[object]:
        try:
            yield object()
        finally:
            entered.set()
            assert release.wait(3)
            if fail_close:
                raise RuntimeError("injected unknown native close")

    monkeypatch.setattr(pg, "_SLOT", slot)
    monkeypatch.setattr(pg, "_QUARANTINE", quarantine)
    monkeypatch.setattr(pg, "_validate", lambda *_: None)
    monkeypatch.setattr(pg, "_binding", binding_fn)
    monkeypatch.setattr(pg, "prepare_guarded", prepare_fn)
    monkeypatch.setattr(pg, "verify_guarded_current", verify_fn)
    monkeypatch.setattr(pg, "source_fallback_ms", lambda _: 7000)
    monkeypatch.setattr(pg, "worker_snapshot", native)

    async def call() -> None:
        async with pg.open_reserved_worker_postgres(
            cast(Database, object()), settings, spec, locator, timeout_s=2
        ):
            body_entered.set()

    pending = asyncio.create_task(call())
    try:
        await body_entered.wait()
        assert await asyncio.to_thread(entered.wait, 2)
        pending.cancel()
        await asyncio.sleep(0)
        assert not pending.done() and not guard.closed and slot.locked()
        with pytest.raises(EngineUnavailable):
            await call()
        assert counts["prepare"] == 1
    finally:
        release.set()
    with pytest.raises(EngineUnavailable if fail_close else asyncio.CancelledError):
        await pending
    assert counts["verify"] == 3
    assert guard.closed is not fail_close
    assert slot.locked() is fail_close
    assert bool(quarantine) is fail_close
    assert counts["close"] == (0 if fail_close else 1)
