"""Real thread completion, cancellation and process-shared native admission."""

from __future__ import annotations

import asyncio
import threading
from dataclasses import replace
from uuid import UUID

import pytest

from datafoundation.gateway import api_fetch
from tests.gateway.test_api_fetch_unit import PLAN, RECORDS


@pytest.mark.asyncio
async def test_native_slot_retained_until_real_close_on_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, release, closed = threading.Event(), threading.Event(), threading.Event()
    original = api_fetch._project

    def blocked(*args: object) -> api_fetch.ApiResult:
        started.set()
        assert release.wait(4)
        try:
            return original(PLAN, RECORDS, 1, False)
        finally:
            closed.set()

    monkeypatch.setattr(api_fetch, "_project", blocked)
    second_entered = asyncio.Event()
    other = replace(PLAN, dataset=replace(PLAN.dataset, tenant_id=UUID(int=999)))

    async def first() -> api_fetch.ApiResult:
        async with api_fetch._slot():
            return await api_fetch._native_project(PLAN, RECORDS, 2, False)

    async def second() -> None:
        async with api_fetch._slot():
            assert closed.is_set()
            second_entered.set()
            # Native result is independently created for alternate tenant, not shared.
            result = await asyncio.to_thread(original, other, RECORDS, 1, False)
            assert result.rows == (("a****f",),)

    first_task = asyncio.create_task(first())
    try:
        assert await asyncio.to_thread(started.wait, 2)
        first_task.cancel()
        other_task = asyncio.create_task(second())
        await asyncio.sleep(0.1)
        first_task.cancel()
        await asyncio.sleep(0.1)
        assert not first_task.done() and not second_entered.is_set()

        # A separate waiter times out while the real native resource stays reserved.
        async def waiter() -> None:
            async with asyncio.timeout(0.05), api_fetch._slot():
                pytest.fail("admission bypass")

        with pytest.raises(TimeoutError):
            await waiter()
        assert not closed.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await first_task
        await other_task
        assert closed.is_set() and second_entered.is_set()
    finally:
        release.set()
        if not first_task.done():
            with pytest.raises(asyncio.CancelledError):
                first_task.cancel()
                await first_task
