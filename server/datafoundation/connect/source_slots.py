"""Bounded per-process source connection capacity shared by trusted callers.

06 §4.5 explicitly limits per process, not the sum across processes. Native
federation holds a weighted lease through actual native/source close; ordinary
source calls hold one through their own confirmed connection cleanup.
"""

from __future__ import annotations

import asyncio
import math
import os
import threading
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID


class SourceCloseUnconfirmed(RuntimeError):
    """A real source connection may still be live; never refund its lease."""


class SourceBusy(RuntimeError):
    def __init__(self) -> None:
        super().__init__("source_busy")


_Key = tuple[UUID, UUID]


@dataclass(eq=False)
class _Waiter:
    maximum: int
    weight: int
    loop: asyncio.AbstractEventLoop
    event: asyncio.Event


class SourceLease:
    def __init__(self, pool: SourceSlots, key: _Key, token: object) -> None:
        self._pool, self._key, self._token = pool, key, token

    def release(self) -> None:
        self._pool._release(self._key, self._token)


class SourceSlots:
    """FIFO per source, finite waiters, no lock held over an await or network."""

    def __init__(self) -> None:
        self._pid = os.getpid()
        self._lock = threading.Lock()
        self._held: dict[_Key, dict[object, tuple[int, int]]] = {}
        self._queues: dict[_Key, deque[_Waiter]] = {}
        self._pending = 0

    def _check(self) -> None:
        if self._pid != os.getpid():
            raise SourceBusy()

    def _notify_locked(self, key: _Key) -> None:
        queue = self._queues.get(key)
        if queue is None:
            return
        while queue:
            waiter = queue[0]
            try:
                waiter.loop.call_soon_threadsafe(waiter.event.set)
                return
            except RuntimeError:
                # A stopped waiting loop cannot acquire a lease. Active
                # reservations are never removed this way.
                queue.popleft()
                self._pending -= 1
        self._queues.pop(key, None)

    def _remove_waiter_locked(self, key: _Key, waiter: _Waiter) -> None:
        queue = self._queues.get(key)
        if queue is not None and waiter in queue:
            queue.remove(waiter)
            self._pending -= 1
            self._notify_locked(key)

    def _release(self, key: _Key, token: object) -> None:
        self._check()
        with self._lock:
            held = self._held.get(key)
            if held is not None:
                held.pop(token, None)
                if not held:
                    self._held.pop(key, None)
                self._notify_locked(key)

    def _grant_locked(self, key: _Key, waiter: _Waiter) -> SourceLease | None:
        queue = self._queues.get(key)
        if not queue or queue[0] is not waiter:
            return None
        held = self._held.get(key, {})
        # A concurrent trusted lower-cap observation can only tighten new
        # admissions. Existing live weights cannot be refunded prematurely.
        limit = min([waiter.maximum, *[w.maximum for w in queue], *[v[1] for v in held.values()]])
        if sum(v[0] for v in held.values()) + waiter.weight > limit:
            return None
        token = object()
        self._held.setdefault(key, {})[token] = (waiter.weight, waiter.maximum)
        queue.popleft()
        self._pending -= 1
        self._notify_locked(key)
        return SourceLease(self, key, token)

    async def acquire(
        self, tenant: UUID, source: UUID, maximum: int, *, weight: int = 1, timeout_s: float = 5
    ) -> SourceLease:
        self._check()
        if (
            not isinstance(tenant, UUID)
            or not isinstance(source, UUID)
            or type(maximum) is not int
            or type(weight) is not int
            or not 1 <= weight <= maximum <= 16
            or type(timeout_s) not in (int, float)
            or not math.isfinite(timeout_s)
            or not 0 <= timeout_s <= 5
        ):
            raise SourceBusy()
        key = (tenant, source)
        waiter = _Waiter(maximum, weight, asyncio.get_running_loop(), asyncio.Event())
        deadline = time.monotonic() + timeout_s
        with self._lock:
            if self._pending >= 256:
                raise SourceBusy()
            self._queues.setdefault(key, deque()).append(waiter)
            self._pending += 1
        try:
            first = True
            while True:
                waiter.event.clear()
                with self._lock:
                    if (not first or timeout_s > 0) and time.monotonic() >= deadline:
                        raise SourceBusy()
                    lease = self._grant_locked(key, waiter)
                    if lease is not None:
                        return lease
                first = False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SourceBusy()
                try:
                    async with asyncio.timeout(remaining):
                        await waiter.event.wait()
                except TimeoutError:
                    raise SourceBusy() from None
        finally:
            with self._lock:
                self._remove_waiter_locked(key, waiter)

    @asynccontextmanager
    async def hold(
        self, tenant: UUID, source: UUID, maximum: int, *, weight: int = 1, timeout_s: float = 5
    ) -> AsyncIterator[SourceLease]:
        lease = await self.acquire(tenant, source, maximum, weight=weight, timeout_s=timeout_s)
        releasable = True
        try:
            yield lease
        except SourceCloseUnconfirmed:
            releasable = False
            raise
        finally:
            if releasable:
                lease.release()

    def active_weight(self, tenant: UUID, source: UUID) -> int:
        self._check()
        with self._lock:
            return sum(v[0] for v in self._held.get((tenant, source), {}).values())


SOURCE_SLOTS = SourceSlots()
