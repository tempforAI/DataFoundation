"""Unknown installations: at most one trusted refresh, never accept a failed discovery."""

from __future__ import annotations

import asyncio

import pytest

from datafoundation.bridge.client import BridgeError
from datafoundation.bridge.installation_lookup import InstallationRefresh

pytestmark = pytest.mark.security


@pytest.mark.asyncio
async def test_bounded_unknown_installation_refresh_and_concurrent_recheck() -> None:
    known: set[tuple[str, str]] = set()
    attempts = 0
    clock = 10.0

    async def lookup(tid: str, iid: str) -> bool:
        return (tid, iid) in known

    async def refresh() -> None:
        nonlocal attempts
        attempts += 1
        await asyncio.sleep(0)
        known.add(("tenant", "installation"))

    checker = InstallationRefresh(lookup, monotonic=lambda: clock)
    assert not await checker.check("tenant", "installation")
    checker.configure(refresh)
    assert all(await asyncio.gather(*[checker.check("tenant", "installation") for _ in range(4)]))
    assert attempts == 1
    assert not await checker.check("tenant", "wrong")
    assert attempts == 1
    clock += 60

    async def denied() -> None:
        nonlocal attempts
        attempts += 1
        raise BridgeError("remote_failure", 503)

    checker.configure(denied)
    assert not await checker.check("tenant", "wrong")
    assert not await checker.check("another", "installation")
    assert attempts == 2
    assert await checker.check("tenant", "installation")
