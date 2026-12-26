"""Typed raw lake writer lock observations; not a connection or lock owner.

05 §1.10 / 08 §4.10: PostgreSQL computes df.advisory_key(name), never a local
hash. Only trusted worker admission may construct this key. Future dedicated
session adapter must prove actual lock ownership, lease and physical close;
these value types confer no authorization and are not a registry.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

_TABLE = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_MAX_WAIT = 600.0
_MAX_OID = (1 << 32) - 1
_MAX_PID = (1 << 31) - 1


class LakeWriteLockUnavailable(RuntimeError):
    def __init__(self) -> None:
        super().__init__("lake_write_lock_unavailable")


@dataclass(frozen=True, repr=False)
class RawLakeWriterKey:
    tenant_id: UUID
    table: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.tenant_id, UUID)
            or self.tenant_id.int == 0
            or type(self.table) is not str
            or not _TABLE.fullmatch(self.table)
            or self.table.startswith("df_")
        ):
            raise LakeWriteLockUnavailable()

    @property
    def name(self) -> str:
        # Canonical UUID and fixed raw schema only; never path/SQL.
        return f"lake:{self.tenant_id}:raw.{self.table}"


@dataclass(frozen=True)
class AdvisoryBigintTag:
    """PostgreSQL splits signed bigint session key into two unsigned OIDs."""

    key: int

    def __post_init__(self) -> None:
        if type(self.key) is not int or not -(1 << 63) <= self.key < (1 << 63):
            raise LakeWriteLockUnavailable()

    @property
    def class_id(self) -> int:
        return (self.key & ((1 << 64) - 1)) >> 32

    @property
    def object_id(self) -> int:
        return self.key & _MAX_OID


@dataclass(frozen=True, repr=False)
class PhysicalLockSession:
    """Observed direct-login connection identity: PID alone is insufficient."""

    database_oid: int
    pid: int
    backend_started_at: datetime

    def __post_init__(self) -> None:
        if (
            type(self.database_oid) is not int
            or not 1 <= self.database_oid <= _MAX_OID
            or type(self.pid) is not int
            or not 1 <= self.pid <= _MAX_PID
            or not isinstance(self.backend_started_at, datetime)
            or self.backend_started_at.utcoffset() is None
        ):
            raise LakeWriteLockUnavailable()


@dataclass(frozen=True, repr=False)
class ExclusiveLockObservation:
    """Exact one actual granted pg_locks row joined to backend identity.

    A pg_locks row cannot reveal reentrant acquisition count. The future
    adapter must additionally enforce one successful try per physical
    connection and never reacquire when checking current ownership.
    """

    session: PhysicalLockSession
    class_id: int
    object_id: int
    object_sub_id: int
    lock_type: str
    mode: str
    granted: bool


def confirmed_exclusive(
    expected_session: PhysicalLockSession,
    tag: AdvisoryBigintTag,
    observations: tuple[ExclusiveLockObservation, ...],
) -> bool:
    """Shape/identity checker for results from one fixed trusted PG query.

    A positive value here is not independently a live database observation.
    Caller must query its actual dedicated connection each time.
    """
    if (
        type(expected_session) is not PhysicalLockSession
        or type(tag) is not AdvisoryBigintTag
        or type(observations) is not tuple
        or len(observations) != 1
    ):
        return False
    observed = observations[0]
    return (
        type(observed) is ExclusiveLockObservation
        and observed.session == expected_session
        and type(observed.class_id) is int
        and observed.class_id == tag.class_id
        and type(observed.object_id) is int
        and observed.object_id == tag.object_id
        and type(observed.object_sub_id) is int
        and observed.object_sub_id == 1  # bigint advisory key, not two-int key
        and observed.lock_type == "advisory"
        and observed.mode == "ExclusiveLock"
        and observed.granted is True
    )


def writer_wait_deadline(start: float, timeout_s: float = _MAX_WAIT) -> float:
    """Bound total wait including dedicated acquisition and retry polls."""
    if (
        type(start) not in (int, float)
        or not math.isfinite(start)
        or start < 0
        or type(timeout_s) not in (int, float)
        or not math.isfinite(timeout_s)
        or not 0 < timeout_s <= _MAX_WAIT
    ):
        raise LakeWriteLockUnavailable()
    result = start + timeout_s
    if not math.isfinite(result) or result <= start:
        raise LakeWriteLockUnavailable()
    return result
