"""Pure shape comparison does not confer native or maintenance rights."""

from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from datafoundation.store.lake_maintenance_contract import (
    LockRow,
    MaintenanceContract,
    MaintenanceLockInvalid,
    ResolvedKey,
    Step,
    compare_maintenance_locks,
    destructive_maintenance_unavailable,
)
from datafoundation.store.lake_write_lock import AdvisoryBigintTag, PhysicalLockSession


def test_exact_shape_never_issues_approval() -> None:
    contract = MaintenanceContract(uuid4(), Step.REWRITE, "zens", "equipment")
    physical = PhysicalLockSession(1, 10, datetime(2026, 12, 25, tzinfo=UTC))
    keys = tuple(
        ResolvedKey(req, AdvisoryBigintTag(i + 1)) for i, req in enumerate(contract.required_order)
    )
    rows = tuple(
        LockRow(physical, k.tag.class_id, k.tag.object_id, 1, "advisory", k.expected.mode, True)
        for k in keys
    )
    exact = compare_maintenance_locks(contract, physical, keys, rows)
    assert exact.exact_shape and not exact.approval_issued
    for wrong in (
        rows[:-1],
        rows + (rows[0],),
        (replace(rows[0], mode="ExclusiveLock"), *rows[1:]),
        (replace(rows[0], granted=False), *rows[1:]),
        (replace(rows[0], physical=replace(physical, pid=11)), *rows[1:]),
    ):
        assert not compare_maintenance_locks(contract, physical, keys, wrong).exact_shape
    assert not compare_maintenance_locks(
        contract, physical, tuple(reversed(keys)), rows
    ).exact_shape
    with pytest.raises(MaintenanceLockInvalid):
        destructive_maintenance_unavailable()


def test_no_arbitrary_names_or_wrong_step_target() -> None:
    tenant = uuid4()
    assert [x.name for x in MaintenanceContract(tenant, Step.EXPIRE).required_order] == [
        "df_backup",
        f"lake_maint:{tenant}",
    ]
    with pytest.raises(MaintenanceLockInvalid):
        MaintenanceContract(tenant, Step.CLEANUP, "raw", "safe")
    with pytest.raises(MaintenanceLockInvalid):
        MaintenanceContract(tenant, Step.REWRITE, "external", "safe")
