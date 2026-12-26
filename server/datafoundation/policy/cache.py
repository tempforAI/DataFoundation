"""Bounded process-local versioned snapshots and visible sets.

Entries never outlive their time limit or appear in repr/log output. The caller
must still verify current tenant, subject, installation and authorization versions.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID


@dataclass(frozen=True)
class _Entry[V]:
    value: V = field(repr=False)
    deadline: float
    weight: int


class BoundedCache[K, V]:
    def __init__(
        self,
        *,
        max_entries: int,
        max_weight: int,
        ttl: float,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        if min(max_entries, max_weight, ttl) <= 0:
            raise ValueError("invalid cache limits")
        self._entries: OrderedDict[K, _Entry[V]] = OrderedDict()
        self._max_entries = max_entries
        self._max_weight = max_weight
        self._ttl = ttl
        self._now = now
        self._weight = 0

    def _remove(self, key: K) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._weight -= entry.weight

    def get(self, key: K) -> V | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        if entry.deadline <= self._now():
            self._remove(key)
            return None
        self._entries.move_to_end(key)
        return entry.value

    def put(self, key: K, value: V, *, weight: int = 1, ttl: float | None = None) -> None:
        self._remove(key)
        age = self._ttl if ttl is None else min(self._ttl, ttl)
        if not 1 <= weight <= self._max_weight or age <= 0:
            return
        now = self._now()
        for expired, entry in list(self._entries.items()):
            if entry.deadline <= now:
                self._remove(expired)
        self._entries[key] = _Entry(value, now + age, weight)
        self._weight += weight
        while len(self._entries) > self._max_entries or self._weight > self._max_weight:
            self._remove(next(iter(self._entries)))

    def discard_where(self, predicate: Callable[[K], bool]) -> None:
        for key in tuple(self._entries):
            if predicate(key):
                self._remove(key)

    def clear(self) -> None:
        self._entries.clear()
        self._weight = 0


# Phase four adds record_epoch when the source-event contract is available.
VisibleKey = tuple[UUID, UUID, int, UUID, UUID, str, str, str]
VisiblePayload = tuple[bool, tuple[tuple[str, ...], ...], frozenset[str]]


def visible_cache(
    *,
    ttl: float = 60,
    now: Callable[[], float] = time.monotonic,
) -> BoundedCache[VisibleKey, VisiblePayload]:
    return BoundedCache(max_entries=2000, max_weight=5_000_000, ttl=ttl, now=now)


def until_boundary(now: datetime, dates: tuple[datetime | None, ...]) -> float:
    """Earliest strictly future grant validity start/end; otherwise a conservative 10 min."""
    return min(
        ((x - now).total_seconds() for x in dates if x is not None and x > now),
        default=600,
    )
