"""Thread-safe interactive snapshot instances (08 §2.3–2.7).

Internal layer, not an authorization boundary. A trusted registry activates a
monotonically newer configuration generation; stale requests cannot reactivate
older credentials. In-flight and constructing instances count towards capacity
until the native connection has actually closed. No production connection
substitution hook is exposed.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from dataclasses import dataclass, field
from types import TracebackType
from typing import TYPE_CHECKING
from uuid import UUID

import duckdb

from .factory import EngineCleanupFailed, EngineUnavailable, SnapshotSpec, open_locked_snapshot

if TYPE_CHECKING:
    from datafoundation.connect.postgres_attach import PreparedPostgres

_LOG = logging.getLogger(__name__)


class EngineBusy(RuntimeError):
    """Capacity or tenant concurrency exhausted (429, Retry-After: 2)."""


@dataclass(frozen=True)
class CacheLimits:
    memory_budget_mib: int
    max_instances: int = 20
    tenant_concurrency: int = 4
    idle_seconds: float = 600
    scan_seconds: float = 60
    busy_seconds: float = 5
    create_seconds: float = 30
    drain_seconds: float = 60

    def __post_init__(self) -> None:
        for value in (self.memory_budget_mib, self.max_instances, self.tenant_concurrency):
            if type(value) is not int or value < 1:
                raise ValueError("invalid engine cache limit")
        for duration in (
            self.idle_seconds,
            self.scan_seconds,
            self.busy_seconds,
            self.create_seconds,
            self.drain_seconds,
        ):
            if not math.isfinite(duration) or duration <= 0:
                raise ValueError("invalid engine cache duration")


@dataclass(eq=False)
class _PendingCursor:
    cursor: duckdb.DuckDBPyConnection | None = None
    failed: bool = False
    taken: bool = False
    canceled: bool = False


@dataclass(eq=False)
class _Entry:
    spec: SnapshotSpec
    generation: int
    created_at: float
    last_used: float
    connection: duckdb.DuckDBPyConnection | None = None
    creating: bool = True
    retired_at: float | None = None
    close_failed: bool = False
    closing: bool = False
    # Initializing callers protect their ready instance until the cursor handoff.
    # This is not native work or a lease; explicit retirement still wins.
    waiters: int = 0
    cursor_lock: threading.Lock = field(default_factory=threading.Lock)
    pending: set[_PendingCursor] = field(default_factory=set)
    leases: set[QueryLease] = field(default_factory=set)


class QueryLease:
    """A single dedicated cursor; its worker alone closes it after execution."""

    def __init__(
        self, cache: InstanceCache, entry: _Entry, cursor: duckdb.DuckDBPyConnection
    ) -> None:
        self._cache = cache
        self._entry = entry
        self._cursor = cursor
        self._lock = threading.Lock()
        self._released = False
        self.interrupted = threading.Event()

    @property
    def cursor(self) -> duckdb.DuckDBPyConnection:
        self._cache._check_process()
        if self._released:
            raise EngineUnavailable("engine lease released")
        return self._cursor

    def _interrupt_worker(self) -> None:
        try:
            self._cursor.interrupt()
        except Exception:
            _LOG.warning("engine cursor interrupt failed")
        finally:
            self._lock.release()

    def interrupt(self) -> None:
        self._cache._check_process()
        self.interrupted.set()
        # A native interrupt/close must not block the cache control plane.
        # At most one native interrupt thread per outstanding lease.
        if not self._lock.acquire(blocking=False):
            return
        if self._released:
            self._lock.release()
            return
        try:
            threading.Thread(
                target=self._interrupt_worker, name="df-engine-interrupt", daemon=True
            ).start()
        except Exception:
            self._lock.release()
            _LOG.error("engine cursor interrupt could not start")

    def mark_bad(self) -> None:
        self._cache._check_process()
        self._cache._mark_bad(self._entry)

    def release(self) -> None:
        self._cache._check_process()
        # Close and interrupt share a lock. Never acquire the cache condition
        # while holding this lock (maintenance may interrupt under the condition).
        close_failed = False
        with self._lock:
            if self._released:
                return
            self._released = True
            try:
                self._cursor.close()
            except Exception:
                close_failed = True
                _LOG.error("engine cursor close failed")
        self._cache._release(self._entry, self, close_failed)

    def __enter__(self) -> QueryLease:
        self._cache._check_process()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.release()


class InstanceCache:
    def __init__(
        self, limits: CacheLimits, *, postgres_mount: PreparedPostgres | None = None
    ) -> None:
        if postgres_mount is not None and (
            limits.memory_budget_mib != 512
            or limits.max_instances != 1
            or limits.tenant_concurrency != 1
        ):
            raise ValueError("invalid one-use engine cache")
        self._one_use = postgres_mount is not None
        self.guarded_source = postgres_mount is not None and postgres_mount.guard is not None
        self._mount = postgres_mount
        self._started = False
        self.limits = limits
        self._pid = os.getpid()
        self._condition = threading.Condition()
        self._entries: set[_Entry] = set()
        self._desired: dict[UUID, tuple[int, SnapshotSpec]] = {}
        self._closed = False
        self._reaper = threading.Thread(
            target=self._maintenance, name="df-engine-reaper", daemon=True
        )
        self._reaper.start()

    def _check_process(self) -> None:
        # A forked child has no creator/reaper threads and may inherit locked
        # conditions and invalid native handles. Reject before touching either.
        if os.getpid() != self._pid:
            raise EngineUnavailable("engine cache belongs to another process")

    @property
    def live_memory_mib(self) -> int:
        """Includes reserved, drained and close-failed instances, not RSS."""
        self._check_process()
        with self._condition:
            return self._memory_locked()

    @property
    def live_instances(self) -> int:
        self._check_process()
        with self._condition:
            return len(self._entries)

    @property
    def live_leases(self) -> int:
        self._check_process()
        with self._condition:
            return sum(len(entry.leases) for entry in self._entries)

    @property
    def pending_cursors(self) -> int:
        """Cursor reservations that may still have native work in flight."""
        self._check_process()
        with self._condition:
            return sum(len(entry.pending) for entry in self._entries)

    def _memory_locked(self) -> int:
        return sum(entry.spec.memory_mib for entry in self._entries)

    def activate(self, spec: SnapshotSpec, generation: int) -> None:
        """Install a trusted registry generation; does not create an instance."""
        self._check_process()
        if (
            spec.role != "server"
            or spec.job_id is not None
            or type(spec.memory_mib) is not int
            or spec.memory_mib != 512
            or type(generation) is not int
            or generation < 0
            or not isinstance(spec.tenant_id, UUID)
        ):
            raise ValueError("invalid interactive instance configuration")
        with self._condition:
            if self._closed:
                raise EngineUnavailable("engine cache closed")
            previous = self._desired.get(spec.tenant_id)
            if previous is not None:
                if generation < previous[0] or (generation == previous[0] and spec != previous[1]):
                    raise EngineUnavailable("stale engine generation")
                if generation == previous[0]:
                    return
            self._desired[spec.tenant_id] = (generation, spec)
            now = time.monotonic()
            for entry in tuple(self._entries):
                if entry.spec.tenant_id == spec.tenant_id and entry.generation != generation:
                    self._retire_locked(entry, now)
            self._reap_locked(now)
            self._condition.notify_all()

    def _retire_locked(self, entry: _Entry, now: float) -> None:
        if entry.retired_at is None:
            entry.retired_at = now
        for pending in entry.pending:
            pending.canceled = True

    def _close_worker(self, entry: _Entry, connection: duckdb.DuckDBPyConnection) -> None:
        failed = False
        try:
            connection.close()
        except Exception:
            failed = True
            _LOG.error("engine instance close failed")
        with self._condition:
            entry.closing = False
            if failed:
                # Unknown native state: keep its budget charged permanently.
                entry.close_failed = True
            else:
                self._entries.discard(entry)
            self._condition.notify_all()

    def _remove_locked(self, entry: _Entry) -> None:
        if entry.creating or entry.leases or entry.pending or entry.close_failed or entry.closing:
            return
        if entry.connection is None:
            self._entries.discard(entry)
            self._condition.notify_all()
            return
        # Closing may block inside the native runtime. Retire and retain the
        # reservation before launching one close worker, not under the condition.
        self._retire_locked(entry, time.monotonic())
        entry.closing = True
        try:
            threading.Thread(
                target=self._close_worker,
                args=(entry, entry.connection),
                name="df-engine-close",
                daemon=True,
            ).start()
        except Exception:
            entry.closing = False
            entry.close_failed = True
            _LOG.error("engine instance close could not start")

    def _reap_locked(self, now: float) -> None:
        for entry in tuple(self._entries):
            retired = entry.retired_at
            if entry.creating and now - entry.created_at >= self.limits.create_seconds:
                self._retire_locked(entry, now)
            if retired is not None and (self._closed or now - retired >= self.limits.drain_seconds):
                for lease in tuple(entry.leases):
                    lease.interrupt()
            if (
                not entry.leases
                and not entry.pending
                and not entry.creating
                and (
                    entry.retired_at is not None
                    or (not entry.waiters and now - entry.last_used >= self.limits.idle_seconds)
                )
            ):
                self._remove_locked(entry)

    def _maintenance(self) -> None:
        with self._condition:
            while True:
                now = time.monotonic()
                self._reap_locked(now)
                if self._closed and not self._entries:
                    return
                # Wake at the earliest future retirement or creation deadline,
                # not a full sweep interval later.
                deadlines = [now + self.limits.scan_seconds]
                for entry in self._entries:
                    if entry.retired_at is not None and entry.leases:
                        drain_deadline = entry.retired_at + self.limits.drain_seconds
                        if self._closed or drain_deadline <= now:
                            deadlines.append(now + min(0.05, self.limits.scan_seconds))
                        else:
                            deadlines.append(drain_deadline)
                    elif entry.creating and entry.retired_at is None:
                        deadlines.append(entry.created_at + self.limits.create_seconds)
                    elif (
                        not entry.leases
                        and not entry.pending
                        and not entry.creating
                        and not entry.waiters
                        and not entry.close_failed
                        and not entry.closing
                    ):
                        deadlines.append(entry.last_used + self.limits.idle_seconds)
                future = [deadline for deadline in deadlines if deadline > now]
                # Repeat interruptions for a still-running draining query without spinning.
                self._condition.wait(timeout=max(0.001, min(future) - now))

    def _has_capacity_locked(self, memory_mib: int) -> bool:
        return (
            len(self._entries) < self.limits.max_instances
            and self._memory_locked() + memory_mib <= self.limits.memory_budget_mib
        )

    def _make_room_locked(self, memory_mib: int) -> bool:
        if memory_mib > self.limits.memory_budget_mib:
            return False
        if self._has_capacity_locked(memory_mib):
            return True
        # Closing instances remain charged. Do not unnecessarily evict others
        # if already-started close workers would free sufficient capacity.
        projected = [entry for entry in self._entries if not entry.closing]
        while (
            len(projected) >= self.limits.max_instances
            or sum(entry.spec.memory_mib for entry in projected) + memory_mib
            > self.limits.memory_budget_mib
        ):
            candidates = [
                entry
                for entry in projected
                if not entry.creating
                and not entry.leases
                and not entry.pending
                and not entry.waiters
                and not entry.close_failed
                and not entry.closing
            ]
            if not candidates:
                return False
            candidate = min(candidates, key=lambda item: item.last_used)
            self._remove_locked(candidate)
            # Failed thread launch keeps the reservation, not projected free.
            if candidate.closing or candidate not in self._entries:
                projected.remove(candidate)
            else:
                return False
        return self._has_capacity_locked(memory_mib)

    def _build(self, entry: _Entry) -> None:
        connection: duckdb.DuckDBPyConnection | None = None
        try:
            if self._one_use:
                with self._condition:
                    mount, self._mount = self._mount, None
                if mount is None:
                    raise EngineUnavailable("one-use mount unavailable")
                try:
                    connection = open_locked_snapshot(entry.spec, postgres_mount=mount)
                finally:
                    mount.discard()
            else:
                connection = open_locked_snapshot(entry.spec)
        except EngineCleanupFailed:
            with self._condition:
                entry.close_failed = True
            _LOG.warning("engine initialization cleanup failed")
        except Exception:
            _LOG.warning("engine instance initialization failed")
        with self._condition:
            entry.creating = False
            entry.connection = connection
            now = time.monotonic()
            entry.last_used = now
            if (
                connection is None
                or self._closed
                or entry.retired_at is not None
                or now - entry.created_at >= self.limits.create_seconds
            ):
                self._retire_locked(entry, now)
                self._remove_locked(entry)
            self._condition.notify_all()

    def _start_locked(self, spec: SnapshotSpec, generation: int, now: float) -> _Entry:
        if self._one_use and self._started:
            raise EngineUnavailable("one-use engine already started")
        self._started = True
        entry = _Entry(spec, generation, now, now)
        self._entries.add(entry)
        try:
            threading.Thread(
                target=self._build, args=(entry,), name="df-engine-create", daemon=True
            ).start()
        except Exception:
            self._entries.discard(entry)
            if self._mount is not None:
                self._mount.discard()
                self._mount = None
            self._condition.notify_all()
            raise EngineUnavailable("engine creation could not start") from None
        return entry

    def _cursor_worker(
        self, entry: _Entry, pending: _PendingCursor, connection: duckdb.DuckDBPyConnection
    ) -> None:
        cursor: duckdb.DuckDBPyConnection
        try:
            # Serialize cursor creation on this parent only, not other tenants.
            with entry.cursor_lock:
                with self._condition:
                    if pending.canceled:
                        entry.pending.discard(pending)
                        self._reap_locked(time.monotonic())
                        self._condition.notify_all()
                        return
                cursor = connection.cursor()
        except Exception:
            with self._condition:
                pending.failed = True
                entry.pending.discard(pending)
                self._retire_locked(entry, time.monotonic())
                self._reap_locked(time.monotonic())
                self._condition.notify_all()
            return
        with self._condition:
            pending.cursor = cursor
            self._condition.notify_all()
            while not pending.taken and not pending.canceled:
                self._condition.wait()
            if pending.taken:
                return
        # Caller timed out, closed, or generation retired. Keep reservation
        # until cursor.close() actually returns; never hold the condition here.
        failed = False
        try:
            cursor.close()
        except Exception:
            failed = True
            _LOG.error("unclaimed engine cursor close failed")
        with self._condition:
            entry.pending.discard(pending)
            if failed:
                entry.close_failed = True
                self._retire_locked(entry, time.monotonic())
            self._reap_locked(time.monotonic())
            self._condition.notify_all()

    def _take_cursor_locked(self, entry: _Entry) -> QueryLease:
        if entry.connection is None:
            raise EngineUnavailable("engine instance not ready")
        pending = _PendingCursor()
        entry.pending.add(pending)
        deadline = time.monotonic() + self.limits.busy_seconds
        try:
            try:
                threading.Thread(
                    target=self._cursor_worker,
                    args=(entry, pending, entry.connection),
                    name="df-engine-cursor",
                    daemon=True,
                ).start()
            except Exception:
                entry.pending.discard(pending)
                self._retire_locked(entry, time.monotonic())
                self._reap_locked(time.monotonic())
                raise EngineUnavailable("engine cursor could not start") from None
            while True:
                if (
                    pending.failed
                    or pending.canceled
                    or entry.retired_at is not None
                    or self._closed
                ):
                    raise EngineUnavailable("engine cursor unavailable")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._retire_locked(entry, time.monotonic())
                    raise EngineUnavailable("engine cursor creation timed out")
                if pending.cursor is not None:
                    lease = QueryLease(self, entry, pending.cursor)
                    entry.leases.add(lease)
                    pending.taken = True
                    entry.pending.discard(pending)
                    entry.last_used = time.monotonic()
                    return lease
                self._condition.wait(timeout=remaining)
        finally:
            if not pending.taken:
                pending.canceled = True
            self._condition.notify_all()

    def acquire(self, tenant_id: UUID, generation: int) -> QueryLease:
        self._check_process()
        if not isinstance(tenant_id, UUID) or type(generation) is not int or generation < 0:
            raise EngineUnavailable("engine generation unavailable")
        busy_deadline: float | None = None
        waited_entry: _Entry | None = None
        with self._condition:
            try:
                while True:
                    now = time.monotonic()
                    self._reap_locked(now)
                    desired = self._desired.get(tenant_id)
                    if self._closed or desired is None or desired[0] != generation:
                        raise EngineUnavailable("engine generation unavailable")
                    if busy_deadline is not None and now >= busy_deadline:
                        raise EngineBusy("engine capacity unavailable")
                    if waited_entry is not None and (
                        waited_entry.retired_at is not None or waited_entry not in self._entries
                    ):
                        raise EngineUnavailable("engine instance initialization failed")
                    entry = next(
                        (
                            item
                            for item in self._entries
                            if item.spec.tenant_id == tenant_id
                            and item.generation == generation
                            and item.retired_at is None
                        ),
                        None,
                    )
                    # Count creating cursors across generations too.
                    tenant_leases = sum(
                        len(item.leases) + len(item.pending)
                        for item in self._entries
                        if item.spec.tenant_id == tenant_id
                    )
                    if entry is None and tenant_leases < self.limits.tenant_concurrency:
                        if self._make_room_locked(desired[1].memory_mib):
                            entry = self._start_locked(desired[1], generation, now)
                    if entry is not None and entry.creating:
                        if waited_entry is None:
                            waited_entry = entry
                            entry.waiters += 1
                        # Instance construction has its own timeout, independent
                        # from capacity waiting before the reservation was acquired.
                        busy_deadline = None
                        remaining = entry.created_at + self.limits.create_seconds - now
                        if remaining <= 0:
                            self._retire_locked(entry, now)
                            raise EngineUnavailable("engine creation timed out")
                        self._condition.wait(timeout=remaining)
                        continue
                    if (
                        entry is not None
                        and entry.connection is not None
                        and tenant_leases < self.limits.tenant_concurrency
                    ):
                        return self._take_cursor_locked(entry)
                    if busy_deadline is None:
                        busy_deadline = now + self.limits.busy_seconds
                    self._condition.wait(timeout=max(0.0, busy_deadline - now))
            finally:
                if waited_entry is not None:
                    waited_entry.waiters -= 1
                    self._condition.notify_all()

    def _release(self, entry: _Entry, lease: QueryLease, close_failed: bool) -> None:
        with self._condition:
            entry.leases.discard(lease)
            now = time.monotonic()
            entry.last_used = now
            if close_failed:
                # Cursor might still hold work; quarantine the underlying instance.
                entry.close_failed = True
                self._retire_locked(entry, now)
            self._reap_locked(now)
            self._condition.notify_all()

    def _mark_bad(self, entry: _Entry) -> None:
        with self._condition:
            self._retire_locked(entry, time.monotonic())
            self._condition.notify_all()

    def close(self, timeout_s: float = 5) -> bool:
        """Stop admissions and interrupt remaining leases. False means still live."""
        self._check_process()
        if not math.isfinite(timeout_s) or timeout_s < 0:
            raise ValueError("invalid engine close timeout")
        deadline = time.monotonic() + timeout_s
        with self._condition:
            self._closed = True
            if self._mount is not None:
                self._mount.discard()
                self._mount = None
            now = time.monotonic()
            for entry in self._entries:
                self._retire_locked(entry, now)
            self._reap_locked(now)
            self._condition.notify_all()
            while self._entries:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(timeout=remaining)
            return True
