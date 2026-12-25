"""Per-process weighted source admission; no PostgreSQL or native work."""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest

from datafoundation.connect import source_slots as slots
from datafoundation.connect.postgres import _close_confirmed


@pytest.mark.asyncio
async def test_weighted_cap_independent_tenant_source_and_idempotent_release() -> None:
    pool = slots.SourceSlots()
    tenant, source, other = uuid4(), uuid4(), uuid4()
    first = await pool.acquire(tenant, source, 3, weight=2)
    second = await pool.acquire(tenant, source, 3)
    assert pool.active_weight(tenant, source) == 3
    with pytest.raises(slots.SourceBusy):
        await pool.acquire(tenant, source, 3, timeout_s=0)
    remote = await pool.acquire(other, source, 1)
    distinct = await pool.acquire(tenant, other, 1)
    assert pool.active_weight(other, source) == 1
    assert pool.active_weight(tenant, other) == 1
    first.release()
    first.release()
    second.release()
    remote.release()
    distinct.release()
    assert not pool._held and not pool._queues and pool._pending == 0


@pytest.mark.asyncio
async def test_fifo_weighted_wait_cancel_and_lower_cap() -> None:
    pool = slots.SourceSlots()
    tenant, source = uuid4(), uuid4()
    held = await pool.acquire(tenant, source, 3, weight=2)
    heavy = asyncio.create_task(pool.acquire(tenant, source, 3, weight=2, timeout_s=1))
    await asyncio.sleep(0)
    light = asyncio.create_task(pool.acquire(tenant, source, 2, weight=1, timeout_s=1))
    await asyncio.sleep(0)
    assert not heavy.done() and not light.done()
    # A canceled waiter must not consume capacity or starve its successor.
    heavy.cancel()
    with pytest.raises(asyncio.CancelledError):
        await heavy
    assert not light.done()
    held.release()
    new = await light
    assert pool.active_weight(tenant, source) == 1
    # The existing lower-cap lease prevents a stale higher-cap request
    # from admitting two more weights while it is still active.
    with pytest.raises(slots.SourceBusy):
        await pool.acquire(tenant, source, 4, weight=2, timeout_s=0)
    third = await pool.acquire(tenant, source, 4, weight=1)
    third.release()
    new.release()
    assert pool._pending == 0 and not pool._queues and not pool._held


@pytest.mark.asyncio
async def test_source_wait_timeout_and_unknown_close_retains_charge() -> None:
    pool = slots.SourceSlots()
    tenant, source = uuid4(), uuid4()
    with pytest.raises(slots.SourceCloseUnconfirmed):
        async with pool.hold(tenant, source, 2, weight=2):
            raise slots.SourceCloseUnconfirmed("synthetic driver close unknown")
    assert pool.active_weight(tenant, source) == 2
    with pytest.raises(slots.SourceBusy):
        await pool.acquire(tenant, source, 2, timeout_s=0.02)
    assert pool.active_weight(tenant, source) == 2 and pool._pending == 0
    for maximum, weight, timeout in (
        (0, 1, 0),
        (1, 2, 0),
        (2, 1, 6),
        (2, True, 0),
        (2, 1, float("nan")),
    ):
        with pytest.raises(slots.SourceBusy):
            await pool.acquire(tenant, source, maximum, weight=weight, timeout_s=timeout)


@pytest.mark.asyncio
async def test_actual_closure_observation_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    class SyntheticConn:
        def __init__(self, confirmed: bool) -> None:
            self.confirmed = confirmed

        async def close(self, timeout: int = 1) -> None:
            pass

        def is_closed(self) -> bool:
            return self.confirmed

    pool = slots.SourceSlots()
    tenant, source = uuid4(), uuid4()
    async with pool.hold(tenant, source, 1):
        await _close_confirmed(SyntheticConn(True))
    assert pool.active_weight(tenant, source) == 0
    with pytest.raises(slots.SourceCloseUnconfirmed):
        async with pool.hold(tenant, source, 1):
            await _close_confirmed(SyntheticConn(False))
    assert pool.active_weight(tenant, source) == 1
    original = os.getpid()
    with monkeypatch.context() as patch:
        patch.setattr(os, "getpid", lambda: original + 1)
        with pytest.raises(slots.SourceBusy):
            await pool.acquire(tenant, source, 1)
        with pytest.raises(slots.SourceBusy):
            pool.active_weight(tenant, source)
