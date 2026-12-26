"""Reserved destructive-maintenance lock shape, not a lock owner/registration.

05 §1.10 / 08 §§4.6,4.10,12.1: shared deployment backup lock precedes
exclusive tenant maintenance and, for compact/rewrite, one table lock.
This describes exact expected lock order and observes a dedicated session.
A matching observation does NOT prove acquisition order, physical native
close, all participant coverage, epoch interlock or authorize maintenance.
Ordinary immutable writers do not acquire df_backup; they remain permitted
during backups per contract.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from uuid import UUID

from datafoundation.store.lake_write_lock import AdvisoryBigintTag, PhysicalLockSession

_TABLE = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_SPACES = frozenset({"raw", "zens", "dwd", "dws", "ads"})


class MaintenanceLockInvalid(RuntimeError):
    def __init__(self) -> None:
        super().__init__("lake_maintenance_lock_unavailable")


class Step(StrEnum):
    EXPIRE = "expire"
    COMPACT = "compact"
    REWRITE = "rewrite"
    CLEANUP = "cleanup"
    ORPHAN_CHECK = "orphan_check"


@dataclass(frozen=True)
class RequiredLock:
    name: str
    mode: str


@dataclass(frozen=True)
class MaintenanceContract:
    tenant: UUID = field(repr=False)
    step: Step
    space: str | None = None
    table: str | None = None

    def __post_init__(self) -> None:
        if type(self.tenant) is not UUID or self.tenant.int == 0 or type(self.step) is not Step:
            raise MaintenanceLockInvalid()
        if self.step in {Step.COMPACT, Step.REWRITE}:
            if (
                self.space not in _SPACES
                or not isinstance(self.table, str)
                or not _TABLE.fullmatch(self.table)
                or self.table.startswith("df_")
            ):
                raise MaintenanceLockInvalid()
        elif self.space is not None or self.table is not None:
            raise MaintenanceLockInvalid()

    @property
    def required_order(self) -> tuple[RequiredLock, ...]:
        base = (
            RequiredLock("df_backup", "ShareLock"),
            RequiredLock(f"lake_maint:{self.tenant}", "ExclusiveLock"),
        )
        if self.step in {Step.COMPACT, Step.REWRITE}:
            return (
                *base,
                RequiredLock(
                    f"lake:{self.tenant}:{self.space}.{self.table}",
                    "ExclusiveLock",
                ),
            )
        return base


@dataclass(frozen=True)
class ResolvedKey:
    """Internal result of the real same DB df.advisory_key(name) query.

    Shape cannot authenticate who issued this object or how the key was
    resolved. Never derive numeric values locally or accept external keys.
    """

    expected: RequiredLock
    tag: AdvisoryBigintTag


@dataclass(frozen=True)
class LockRow:
    physical: PhysicalLockSession = field(repr=False)
    class_id: int
    object_id: int
    object_sub_id: int
    lock_type: str
    mode: str
    granted: bool


@dataclass(frozen=True)
class MaintenanceComparison:
    exact_shape: bool
    # No code here performs acquisitions, observes durable lease or native
    # ownership, or verifies rotation interlock. Approval cannot be issued.
    approval_issued: bool = field(default=False, init=False)


def compare_maintenance_locks(
    contract: MaintenanceContract,
    physical: PhysicalLockSession,
    resolved_in_order: tuple[ResolvedKey, ...],
    rows: tuple[LockRow, ...],
) -> MaintenanceComparison:
    """Compare observed exact set only; the controller's order remains unproved.

    A future real session adapter must resolve keys and acquire them in fixed
    order exactly once, bind actual identity/lease, verify no reentrant or
    unknown locks and durably fence uncertain native close. This pure
    comparison is not an acquisition or permission.
    """
    if (
        type(contract) is not MaintenanceContract
        or type(physical) is not PhysicalLockSession
        or type(resolved_in_order) is not tuple
        or type(rows) is not tuple
        or len(resolved_in_order) != len(contract.required_order)
        or len(rows) != len(resolved_in_order)
        or any(
            type(k) is not ResolvedKey or type(k.tag) is not AdvisoryBigintTag
            for k in resolved_in_order
        )
        or tuple(k.expected for k in resolved_in_order) != contract.required_order
        or len({k.tag.key for k in resolved_in_order}) != len(resolved_in_order)
    ):
        return MaintenanceComparison(False)
    expected = {(k.tag.class_id, k.tag.object_id, k.expected.mode) for k in resolved_in_order}
    actual = set()
    for row in rows:
        if (
            type(row) is not LockRow
            or row.physical != physical
            or type(row.class_id) is not int
            or type(row.object_id) is not int
            or type(row.object_sub_id) is not int
            or row.object_sub_id != 1
            or row.lock_type != "advisory"
            or row.granted is not True
            or row.mode not in {"ShareLock", "ExclusiveLock"}
        ):
            return MaintenanceComparison(False)
        actual.add((row.class_id, row.object_id, row.mode))
    return MaintenanceComparison(len(actual) == len(rows) and actual == expected)


def destructive_maintenance_unavailable() -> None:
    """Missing live all-writer/rotation/maintenance ownership proof: fail closed."""
    raise MaintenanceLockInvalid()
