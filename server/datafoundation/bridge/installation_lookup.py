"""Bounded signed-token installation re-discovery using the complete-list reconciler."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

from datafoundation.bridge.client import BridgeError
from datafoundation.bridge.pairing import PairingError
from datafoundation.bridge.tokens import InstallationLookup
from datafoundation.store import StoreError


class InstallationRefresh:
    def __init__(
        self, lookup: InstallationLookup, *, monotonic: Callable[[], float] = time.monotonic
    ) -> None:
        self._lookup = lookup
        self._now = monotonic
        self._last = float("-inf")
        self._lock = asyncio.Lock()
        self._refresh: Callable[[], Awaitable[None]] | None = None

    def configure(self, refresh: Callable[[], Awaitable[None]]) -> None:
        self._refresh = refresh

    async def check(self, tenant: str, installation: str) -> bool:
        if await self._lookup(tenant, installation):
            return True
        # Signature verification precedes this call. One global attempt per minute.
        if self._refresh is None:
            return False
        async with self._lock:
            if await self._lookup(tenant, installation):
                return True
            now = self._now()
            if now - self._last < 60:
                return False
            self._last = now
            try:
                await asyncio.wait_for(self._refresh(), timeout=3)
            except (TimeoutError, BridgeError, PairingError, StoreError):
                return False
            return await self._lookup(tenant, installation)
