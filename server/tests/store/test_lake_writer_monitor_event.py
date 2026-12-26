"""Deterministic monitor signal orchestration with synthetic non-native witnesses."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import duckdb
import pytest

from datafoundation.engine import lake_writer_monitor as monitor
from datafoundation.engine.lake_sync_append import LakeTarget
from datafoundation.engine.lake_sync_full import FullCommit
from datafoundation.engine.lake_sync_initial import InitialFullWitness
from datafoundation.engine.lake_writer_lifecycle import (
    InitialWriterUnconfirmed,
    ReservedInitialWriterLifecycle,
)
from datafoundation.pipeline.raw_initial_writer_plan import bind_committed_initial_start
from datafoundation.store.lake_write_session import DedicatedRawWriterLock
from tests.store.test_raw_initial_writer_lifecycle import _plan


def _owner_and_witness() -> tuple[ReservedInitialWriterLifecycle, InitialFullWitness]:
    plan, started = _plan()
    owner = ReservedInitialWriterLifecycle(bind_committed_initial_start(plan, started))
    owner._observe_mount_application("df-lake-c-" + uuid4().hex)
    owner._before_invocation()
    target = LakeTarget(
        started.admission.tenant,
        started.target_dataset_id,
        started.admission.definition.target_name,
        1,
        2,
        uuid4(),
    )
    commit = FullCommit(
        started.admission.run_id,
        started.target_dataset_id,
        started.admission.definition.digest(),
        0,
        started.input_rows,
    )
    return owner, InitialFullWitness(target, 1, commit)


@pytest.mark.asyncio
async def test_monitor_observes_same_event_after_actual_check() -> None:
    owner, _ = _owner_and_witness()
    event = threading.Event()
    checks: list[bool] = []

    async def current() -> None:
        checks.append(True)
        event.set()

    lock = cast(DedicatedRawWriterLock, SimpleNamespace(assert_current=current))
    with pytest.raises(InitialWriterUnconfirmed):
        await monitor._monitor_actual(owner, lock, asyncio.Event(), float("inf"), event)
    assert checks == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("already_set", [True, False])
async def test_completed_witness_never_authorized_after_same_event(
    monkeypatch: pytest.MonkeyPatch, already_set: bool
) -> None:
    owner, witness = _owner_and_witness()
    event = threading.Event()
    checks: list[bool] = []

    class FakeLock:
        _key = owner._started.plan.key
        _lease = owner._started.plan.lease

        async def assert_current(self) -> None:
            checks.append(True)
            event.set()

    class FakeConnection:
        def interrupt(self) -> None:
            pytest.fail("completed synthetic Task has no active native call")

    async def monitor_waits_for_actual_join(
        _owner: ReservedInitialWriterLifecycle,
        _lock: object,
        stop: asyncio.Event,
        _deadline: float,
        same_event: threading.Event,
    ) -> None:
        assert same_event is event
        await stop.wait()

    async def completed() -> InitialFullWitness:
        return witness

    # Pure shape/orchestration only, no native connection or DB lease proof.
    monkeypatch.setattr(monitor, "DedicatedRawWriterLock", FakeLock)
    monkeypatch.setattr(monitor, "duckdb", SimpleNamespace(DuckDBPyConnection=FakeConnection))
    monkeypatch.setattr(monitor, "_monitor_actual", monitor_waits_for_actual_join)
    native = asyncio.create_task(completed())
    await native
    if already_set:
        event.set()
    with pytest.raises(InitialWriterUnconfirmed):
        await monitor._await_owned_initial_writer(
            owner,
            cast(DedicatedRawWriterLock, FakeLock()),
            cast(duckdb.DuckDBPyConnection, FakeConnection()),
            native,
            event,
        )
    assert owner._witness is witness and owner._interrupted
    assert checks == ([] if already_set else [True])
