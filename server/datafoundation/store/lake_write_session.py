"""Reserved physical PostgreSQL raw rewrite lock, source-only/unregistered.

No native work may be admitted by this component alone. The future worker
owner must bind actual native lifecycle/interrupt/close and commit witness
before exposing a rewrite runtime. This module deliberately permits closing
only the unused control component; an attached native owner is future work.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import threading
import time
from collections.abc import Awaitable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

import asyncpg
from asyncpg.pool import PoolConnectionProxy

from datafoundation.config import Role, Settings

from .db import Database, Tx
from .lake_write_lock import (
    AdvisoryBigintTag,
    ExclusiveLockObservation,
    LakeWriteLockUnavailable,
    PhysicalLockSession,
    RawLakeWriterKey,
    confirmed_exclusive,
    writer_wait_deadline,
)
from .selfcheck import _confirm_same_database, check_connection

_PID = os.getpid()
_SLOT = threading.Lock()
_QUARANTINE: list[object] = []
_IO_TIMEOUT = 2.0
_POLL = 0.1


class LakeWriteLockBusy(LakeWriteLockUnavailable):
    """Bounded wait elapsed before any native work."""


class LakeWriteLockLost(LakeWriteLockUnavailable):
    """Actual current session/key/job identity is not confirmed."""


class LakeWriteLockCleanupUnconfirmed(LakeWriteLockUnavailable):
    """Do not publish/retry or release quarantined admission."""


@dataclass(frozen=True, repr=False)
class RawSyncLease:
    """Trusted immutable sync attempt binding; DB lease is still authoritative."""

    tenant_id: UUID
    job_id: UUID
    sync_id: UUID
    run_id: UUID
    attempts: int
    locked_by: str = field(repr=False)
    definition_updated_at: datetime
    lease_lost: asyncio.Event = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if (
            not all(
                isinstance(value, UUID) and value.int != 0
                for value in (self.tenant_id, self.job_id, self.sync_id, self.run_id)
            )
            or type(self.attempts) is not int
            or self.attempts < 1
            or type(self.locked_by) is not str
            or not 1 <= len(self.locked_by) <= 255
            or not isinstance(self.definition_updated_at, datetime)
            or self.definition_updated_at.utcoffset() is None
            or type(self.lease_lost) is not asyncio.Event
        ):
            raise LakeWriteLockUnavailable()


async def _settled[T](awaitable: Awaitable[T]) -> tuple[T, bool]:
    task = asyncio.ensure_future(awaitable)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    if task.cancelled():
        raise LakeWriteLockCleanupUnconfirmed()
    return task.result(), cancelled


def _remaining(deadline: float) -> float:
    result = deadline - time.monotonic()
    if result <= 0:
        raise LakeWriteLockBusy()
    return min(result, _IO_TIMEOUT)


async def _lease_current(
    db: Database,
    lease: RawSyncLease,
    key: RawLakeWriterKey,
    *,
    physical: Any | None = None,
    timeout: float = _IO_TIMEOUT,
) -> None:
    if lease.lease_lost.is_set() or lease.tenant_id != key.tenant_id:
        raise LakeWriteLockLost()

    async def check(tx: Tx) -> None:
        if physical is not None:
            # Two distinct actual transactions only during the short same-DB
            # challenge; neither spans native execution.
            await _confirm_same_database(tx, Tx(physical))
        current = await tx.fetchval(
            """SELECT 1 FROM df.df_jobs j
               JOIN df.syncs s ON s.tenant_id=j.tenant_id AND s.id=j.target_id
               JOIN df.sync_runs r ON r.tenant_id=s.tenant_id AND r.sync_id=s.id
               AND r.job_id=j.id
               WHERE j.tenant_id=$1 AND j.id=$2 AND j.target_id=$3 AND r.id=$4
                 AND j.kind='sync_run' AND j.status='running'
                 AND j.attempts=$5 AND j.locked_by=$6
                 AND j.locked_until>=clock_timestamp()
                 AND j.payload=jsonb_build_object('run_id',$4::uuid::text)
                 AND r.status='running' AND r.mode=s.mode
                 AND s.enabled AND s.state='active'
                 AND s.updated_at=$7 AND s.target_name=$8
                 AND s.mode IN ('full','merge')""",
            lease.tenant_id,
            lease.job_id,
            lease.sync_id,
            lease.run_id,
            lease.attempts,
            lease.locked_by,
            lease.definition_updated_at,
            key.table,
        )
        if current != 1:
            raise LakeWriteLockLost()

    try:
        async with asyncio.timeout(timeout):
            if physical is None:
                async with db.in_tenant(lease.tenant_id) as tx:
                    await check(tx)
            else:
                if physical.is_closed() or physical.is_in_transaction():
                    raise LakeWriteLockLost()
                async with physical.transaction():
                    async with db.in_tenant(lease.tenant_id) as tx:
                        await check(tx)
        if lease.lease_lost.is_set():
            raise LakeWriteLockLost()
    except LakeWriteLockUnavailable:
        raise
    except Exception:
        raise LakeWriteLockLost() from None


_SESSION_SQL = """SELECT d.oid::bigint AS database_oid,
    pg_catalog.pg_backend_pid() AS pid,a.backend_start,
    d.datname AS database_name,pg_catalog.pg_postmaster_start_time() AS server_started,
    pg_catalog.host(pg_catalog.inet_server_addr()) AS server_address,
    pg_catalog.inet_server_port() AS server_port,
    current_user='df_app' AND session_user='df_app' AS valid
    FROM pg_catalog.pg_database d JOIN pg_catalog.pg_stat_activity a ON a.datid=d.oid
    WHERE d.datname=current_database() AND a.pid=pg_catalog.pg_backend_pid()
      AND a.backend_type='client backend'"""

_LOCK_SQL = """SELECT l.database::bigint AS database_oid,l.pid,a.backend_start,
    l.classid::bigint AS class_id,l.objid::bigint AS object_id,l.objsubid AS object_sub_id,
    l.locktype AS lock_type,l.mode,l.granted
    FROM pg_catalog.pg_locks l JOIN pg_catalog.pg_stat_activity a ON a.pid=l.pid
    WHERE l.pid=pg_catalog.pg_backend_pid() AND l.locktype='advisory'"""


@dataclass(frozen=True, repr=False)
class _DatabasePeer:
    database_oid: int
    database_name: str
    server_started: datetime
    server_address: str
    server_port: int


def _peer(row: Any) -> _DatabasePeer:
    try:
        address = str(ipaddress.ip_address(row["server_address"]))
        port = row["server_port"]
        started = row["server_started"]
        database = row["database_name"]
        oid = row["database_oid"]
        if (
            type(port) is not int
            or not 1 <= port <= 65535
            or not isinstance(started, datetime)
            or started.utcoffset() is None
            or type(database) is not str
            or not database
            or type(oid) is not int
            or not 1 <= oid < (1 << 32)
        ):
            raise LakeWriteLockLost()
        return _DatabasePeer(oid, database, started, address, port)
    except Exception:
        raise LakeWriteLockLost() from None


async def _identity(conn: Any, timeout: float) -> tuple[PhysicalLockSession, _DatabasePeer]:
    if conn.is_closed() or conn.is_in_transaction():
        raise LakeWriteLockLost()
    row = await conn.fetchrow(_SESSION_SQL, timeout=timeout)
    if row is None or row["valid"] is not True:
        raise LakeWriteLockLost()
    return PhysicalLockSession(row["database_oid"], row["pid"], row["backend_start"]), _peer(row)


async def _observations(conn: Any, timeout: float) -> tuple[ExclusiveLockObservation, ...]:
    rows = await conn.fetch(_LOCK_SQL, timeout=timeout)
    # No fresh session should own unrelated advisory locks. Keep exact shape.
    return tuple(
        ExclusiveLockObservation(
            PhysicalLockSession(row["database_oid"], row["pid"], row["backend_start"]),
            row["class_id"],
            row["object_id"],
            row["object_sub_id"],
            row["lock_type"],
            row["mode"],
            row["granted"],
        )
        for row in rows
    )


@dataclass(frozen=True, repr=False)
class _BoundControlIdentity:
    """Process-local identity from the exact trusted native-owner adapter."""

    owner_token: object = field(repr=False)
    guard_token: object = field(repr=False)
    attempt_id: UUID
    key: RawLakeWriterKey
    lease: RawSyncLease = field(repr=False)


@dataclass(frozen=True, repr=False)
class _BoundControlCleanupFacts:
    """Produced only at the actual successful physical-close boundary."""

    binding: _BoundControlIdentity = field(repr=False)
    session: PhysicalLockSession
    peer: _DatabasePeer
    tag: AdvisoryBigintTag
    clean_unlock: bool


class DedicatedRawWriterLock:
    """Private one-use reserved control session, not a native admission token."""

    def __init__(
        self,
        db: Database,
        pool: Any,
        proxy: Any,
        conn: Any,
        key: RawLakeWriterKey,
        lease: RawSyncLease,
    ) -> None:
        self._db, self._pool, self._proxy, self._conn = db, pool, proxy, conn
        self._key, self._lease = key, lease
        self._session: PhysicalLockSession | None = None
        self._peer: _DatabasePeer | None = None
        self._tag: AdvisoryBigintTag | None = None
        self._held = False
        self._try_unknown = False
        self._closed = False
        self._invalid = False
        self._quarantined = False
        self._operation = asyncio.Lock()
        self._guard_token = object()
        self._owner_binding: _BoundControlIdentity | None = None
        self._cleanup_facts: _BoundControlCleanupFacts | None = None
        self.lost = asyncio.Event()

    def _check_connection(self) -> None:
        # Locked asyncpg 0.32.0 explicitly detaches the proxy on physical
        # close. Retain its exact underlying connection for local confirmation,
        # never use it as a replacement after reconnect.
        if (
            os.getpid() != _PID
            or self._closed
            or self._proxy._con is not self._conn
            or self._conn.is_closed()
        ):
            raise LakeWriteLockLost()

    async def _claim(self, deadline: float) -> None:
        self._check_connection()
        async with asyncio.timeout(_remaining(deadline)):
            await check_connection(Tx(self._conn))
        self._session, self._peer = await _identity(self._conn, _remaining(deadline))
        if await _observations(self._conn, _remaining(deadline)):
            raise LakeWriteLockLost()
        key = await self._conn.fetchval(
            "SELECT df.advisory_key($1)", self._key.name, timeout=_remaining(deadline)
        )
        self._tag = AdvisoryBigintTag(key)
        while True:
            await _lease_current(
                self._db,
                self._lease,
                self._key,
                physical=self._conn,
                timeout=_remaining(deadline),
            )
            self._check_connection()
            self._try_unknown = True
            result, cancelled = await _settled(
                self._conn.fetchval(
                    "SELECT pg_catalog.pg_try_advisory_lock($1::bigint)",
                    self._tag.key,
                    timeout=_remaining(deadline),
                )
            )
            if result is True:
                self._held = True
            elif result is not False:
                raise LakeWriteLockLost()
            self._try_unknown = False
            if cancelled:
                raise asyncio.CancelledError()
            if self._held:
                # Absolutely no further try/acquire call after success.
                await self._assert_current(_remaining(deadline))
                return
            await asyncio.sleep(min(_POLL, _remaining(deadline)))

    async def _assert_current(self, timeout: float) -> None:
        self._check_connection()
        if self._invalid or not self._held or self._session is None or self._tag is None:
            raise LakeWriteLockLost()
        async with asyncio.timeout(timeout):
            if await _identity(self._conn, timeout) != (
                self._session,
                self._peer,
            ) or not confirmed_exclusive(
                self._session, self._tag, await _observations(self._conn, timeout)
            ):
                raise LakeWriteLockLost()
            await _lease_current(
                self._db, self._lease, self._key, physical=self._conn, timeout=timeout
            )
            if await _identity(self._conn, timeout) != (
                self._session,
                self._peer,
            ) or not confirmed_exclusive(
                self._session, self._tag, await _observations(self._conn, timeout)
            ):
                raise LakeWriteLockLost()

    async def assert_current(self) -> None:
        """Recheck same actual backend + real job lease; never reacquire."""
        async with self._operation:
            try:
                await self._assert_current(_IO_TIMEOUT)
            except asyncio.CancelledError:
                self._invalid = True
                self.lost.set()
                raise
            except Exception:
                self._invalid = True
                self.lost.set()
                raise LakeWriteLockLost() from None

    async def _assert_reserved_publication_held(self, tx: Tx) -> None:
        """Read-only same metadata transaction observation of our raw guard.

        No second business transaction, new lock or widened authority. This
        cannot fence a physical connection loss between observation and COMMIT.
        Only an unbound reserved reader/publication guard may use this path.
        The caller already holds the actual tenant/job locks in its transaction.
        """
        try:
            self._check_connection()
            if (
                type(tx) is not Tx
                or self._operation.locked()
                or self._invalid
                or self._quarantined
                or not self._held
                or self._try_unknown
                or self.lost.is_set()
                or self._owner_binding is not None
                or self._session is None
                or self._peer is None
                or self._tag is None
            ):
                raise LakeWriteLockLost()
            # Only pg_catalog identity and the exact real old backend's
            # advisory rows, from the already-open metadata transaction.
            # Do not lock, ping a replacement, or take tenant context again.
            rows = await tx.fetch(
                """SELECT d.oid::bigint AS database_oid,d.datname AS database_name,
                   pg_catalog.pg_postmaster_start_time() AS server_started,
                   pg_catalog.host(pg_catalog.inet_server_addr()) AS server_address,
                   pg_catalog.inet_server_port() AS server_port,
                   l.pid,a.backend_start,l.classid::bigint AS class_id,
                   l.objid::bigint AS object_id,l.objsubid AS object_sub_id,
                   l.locktype AS lock_type,l.mode,l.granted
                   FROM pg_catalog.pg_database d JOIN pg_catalog.pg_stat_activity a ON a.datid=d.oid
                   JOIN pg_catalog.pg_locks l ON l.pid=a.pid AND l.database=d.oid
                   WHERE d.datname=current_database() AND a.pid=$1 AND a.backend_start=$2
                     AND a.backend_type='client backend' AND a.usename='df_app'
                     AND current_user='df_app' AND session_user='df_app'
                     AND l.locktype='advisory'""",
                self._session.pid,
                self._session.backend_started_at,
            )
            if len(rows) != 1 or _peer(rows[0]) != self._peer:
                raise LakeWriteLockLost()
            row = rows[0]
            observation = ExclusiveLockObservation(
                PhysicalLockSession(row["database_oid"], row["pid"], row["backend_start"]),
                row["class_id"],
                row["object_id"],
                row["object_sub_id"],
                row["lock_type"],
                row["mode"],
                row["granted"],
            )
            self._check_connection()
            if self._operation.locked() or not confirmed_exclusive(
                self._session, self._tag, (observation,)
            ):
                raise LakeWriteLockLost()
        except asyncio.CancelledError:
            self._invalid = True
            self.lost.set()
            raise
        except Exception:
            self._invalid = True
            self.lost.set()
            raise LakeWriteLockLost() from None

    async def _bind_owner(self, binding: _BoundControlIdentity) -> None:
        """One-use binding before C native ownership, after actual journal lock."""
        async with self._operation:
            if (
                type(binding) is not _BoundControlIdentity
                or self._owner_binding is not None
                or self._cleanup_facts is not None
                or self._closed
                or self._quarantined
                or binding.guard_token is not self._guard_token
                or binding.key != self._key
                or binding.lease is not self._lease
                or not isinstance(binding.attempt_id, UUID)
                or binding.attempt_id.int == 0
            ):
                raise LakeWriteLockUnavailable()
            try:
                await self._assert_current(_IO_TIMEOUT)
            except asyncio.CancelledError:
                self._invalid = True
                self.lost.set()
                raise
            except Exception:
                self._invalid = True
                self.lost.set()
                raise LakeWriteLockLost() from None
            self._owner_binding = binding

    async def _close_and_verify(self) -> None:
        # Unused control or the trusted bound adapter after actual C receipt.
        # Await physical close, then actual old-session absence on a spare
        # authenticated same pool connection, not just a detached proxy.
        failed = False
        if self._held and not self._try_unknown:
            try:
                self._check_connection()
                if self._session is None or self._tag is None:
                    raise LakeWriteLockLost()
                if await _identity(self._conn, _IO_TIMEOUT) != (
                    self._session,
                    self._peer,
                ) or not confirmed_exclusive(
                    self._session, self._tag, await _observations(self._conn, _IO_TIMEOUT)
                ):
                    raise LakeWriteLockLost()
                if (
                    await self._conn.fetchval(
                        "SELECT pg_catalog.pg_advisory_unlock($1::bigint)",
                        self._tag.key,
                        timeout=_IO_TIMEOUT,
                    )
                    is not True
                ):
                    raise LakeWriteLockLost()
                self._held = False
                if await _observations(self._conn, _IO_TIMEOUT):
                    raise LakeWriteLockLost()
            except Exception:
                failed = True
        elif self._try_unknown:
            failed = True
        try:
            # Locked asyncpg 0.32.0 Connection.close() always invokes its
            # _cleanup() in finally, even after protocol abort/is_closed.
            # This is the exact private physical connection acquired above;
            # never close a replacement proxy or return an attached holder.
            await self._conn.close(timeout=_IO_TIMEOUT)
            if self._conn.is_closed() is not True or self._proxy._con is not None:
                raise LakeWriteLockCleanupUnconfirmed()
            if self._session is None or self._peer is None:
                # No validated backend identity: do not invent absence proof.
                raise LakeWriteLockCleanupUnconfirmed()
            async with asyncio.timeout(_IO_TIMEOUT):
                async with self._db.platform() as tx:
                    await check_connection(tx)
                    row = await tx.fetchrow(
                        """SELECT d.oid::bigint AS database_oid,d.datname AS database_name,
                           pg_catalog.pg_postmaster_start_time() AS server_started,
                           pg_catalog.host(pg_catalog.inet_server_addr()) AS server_address,
                           pg_catalog.inet_server_port() AS server_port,
                           NOT EXISTS(SELECT 1 FROM pg_catalog.pg_stat_activity a
                             WHERE a.datid=d.oid AND a.pid=$1 AND a.backend_start=$2) AS gone
                           FROM pg_catalog.pg_database d WHERE d.datname=current_database()
                             AND current_user='df_app' AND session_user='df_app'""",
                        self._session.pid,
                        self._session.backend_started_at,
                    )
                    if row is None or _peer(row) != self._peer or row["gone"] is not True:
                        raise LakeWriteLockCleanupUnconfirmed()
        except BaseException:
            raise LakeWriteLockCleanupUnconfirmed() from None
        # Capture facts only from this very actual close. A stale closed
        # flag, external bool or already-returned proxy cannot mint them.
        binding = self._owner_binding
        facts = None
        if binding is not None:
            if self._session is None or self._peer is None or self._tag is None:
                raise LakeWriteLockCleanupUnconfirmed()
            facts = _BoundControlCleanupFacts(
                binding, self._session, self._peer, self._tag, not failed
            )
        self._closed = True
        _SLOT.release()
        self._cleanup_facts = facts
        if failed:
            # Actual close is confirmed; unsuccessful unlock is still not a
            # successful operation or valid publication.
            raise LakeWriteLockLost()

    async def _close_current_operation(self) -> None:
        if self._quarantined:
            raise LakeWriteLockCleanupUnconfirmed()
        try:
            _, cancelled = await _settled(self._close_and_verify())
        except LakeWriteLockCleanupUnconfirmed:
            self._quarantined = True
            _QUARANTINE.append(self)
            raise
        if cancelled:
            raise asyncio.CancelledError()

    async def close_unused(self) -> None:
        """Only a reserved control component with no bound native owner."""
        async with self._operation:
            if self._owner_binding is not None:
                raise LakeWriteLockUnavailable()
            if self._closed:
                return
            await self._close_current_operation()

    async def _close_bound_after_native(self, binding: _BoundControlIdentity) -> None:
        """Private adapter only, after verifying the actual matching C receipt."""
        async with self._operation:
            if (
                self._owner_binding is not binding
                or binding.guard_token is not self._guard_token
                or binding.lease is not self._lease
                or self._closed
            ):
                raise LakeWriteLockUnavailable()
            await self._close_current_operation()

    def _consume_cleanup_facts(self, binding: _BoundControlIdentity) -> _BoundControlCleanupFacts:
        """One-time consume exact facts, never infer proof from self._closed."""
        facts = self._cleanup_facts
        if (
            facts is None
            or facts.binding is not binding
            or self._owner_binding is not binding
            or binding.guard_token is not self._guard_token
            or binding.lease is not self._lease
            or facts.session != self._session
            or facts.peer != self._peer
            or facts.tag != self._tag
            or self._quarantined
        ):
            raise LakeWriteLockCleanupUnconfirmed()
        self._cleanup_facts = None
        return facts


async def acquire_reserved_raw_sync_lock(
    db: Database,
    settings: Settings,
    key: RawLakeWriterKey,
    lease: RawSyncLease,
    *,
    timeout_s: float = 600,
) -> DedicatedRawWriterLock:
    """Acquire actual dedicated lock for independent control-component testing.

    No actual native registration/invocation. A future trusted native owner
    must retain this session and bind actual interrupt/close; only then can a
    publication path exist. Unknown outcomes are not automatic retries.
    """
    if (
        os.getpid() != _PID
        or asyncpg.__version__ != "0.32.0"
        or settings.role is not Role.WORKER
        or settings.tier != 2
        or type(key) is not RawLakeWriterKey
        or type(lease) is not RawSyncLease
        or key.tenant_id != lease.tenant_id
    ):
        raise LakeWriteLockUnavailable()
    pool = db._pool
    actual_max = pool.get_max_size()
    if type(actual_max) is not int or actual_max < 2 or actual_max != settings.db_pool_size:
        raise LakeWriteLockUnavailable()
    deadline = writer_wait_deadline(time.monotonic(), timeout_s)
    while True:
        await _lease_current(db, lease, key, timeout=_remaining(deadline))
        if _SLOT.acquire(blocking=False):
            break
        await asyncio.sleep(min(_POLL, _remaining(deadline)))
    proxy = None
    holder: DedicatedRawWriterLock | None = None
    try:
        while True:
            try:
                proxy, cancelled = await _settled(pool.acquire(timeout=_remaining(deadline)))
                break
            except TimeoutError:
                await _lease_current(db, lease, key, timeout=_remaining(deadline))
        if type(proxy) is not PoolConnectionProxy or type(proxy._con) is not asyncpg.Connection:
            raise LakeWriteLockCleanupUnconfirmed()
        holder = DedicatedRawWriterLock(db, pool, proxy, proxy._con, key, lease)
        if cancelled:
            raise asyncio.CancelledError()
        await holder._claim(deadline)
        return holder
    except BaseException as exc:
        if holder is not None:
            await holder.close_unused()
        elif proxy is not None:
            # Unknown locked-driver structure: never blindly reset/recycle.
            _QUARANTINE.append(proxy)
            raise LakeWriteLockCleanupUnconfirmed() from None
        elif isinstance(exc, LakeWriteLockCleanupUnconfirmed):
            # Checkout completion itself may be unconfirmed.
            _QUARANTINE.append(pool)
        else:
            _SLOT.release()
        raise
