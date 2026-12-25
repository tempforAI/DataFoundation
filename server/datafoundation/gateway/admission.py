"""Bounded session-lifetime query ID replay protection (process-local)."""

from __future__ import annotations

import heapq
from uuid import UUID

from .rewrite import GatewayError


class QueryReplayWindow:
    """Retain a used ID through the originating session's expiry.

    No eviction of valid reservations at capacity: reject new work instead.
    The caller serializes access under its existing admission lock.
    """

    def __init__(self, capacity: int = 100_000) -> None:
        self._capacity = capacity
        self._keys: set[tuple[UUID, UUID]] = set()
        self._expires: list[tuple[float, tuple[UUID, UUID]]] = []

    def reserve(self, key: tuple[UUID, UUID], now: float, until: float) -> None:
        while self._expires and self._expires[0][0] <= now:
            _, expired = heapq.heappop(self._expires)
            self._keys.remove(expired)
        if key in self._keys:
            raise GatewayError("engine_busy", "query ID already used")
        if len(self._keys) >= self._capacity:
            raise GatewayError("engine_busy", "query ID admission full")
        self._keys.add(key)
        heapq.heappush(self._expires, (until, key))
