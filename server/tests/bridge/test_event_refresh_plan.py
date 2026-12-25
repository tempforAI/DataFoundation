from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from datafoundation.bridge.event_refresh_plan import (
    InboxSignal,
    RefreshInvalid,
    RefreshState,
    plan_refresh,
)

NOW = datetime(2026, 12, 1, tzinfo=UTC)
TENANT = UUID(int=1)
STATE = RefreshState(TENANT, 8, 3, frozenset({"equipment"}), frozenset({"equipment", "orders"}))


def _signal(
    seq: int, kind: str, version: int | None, key: str | None = None, age: int = 0
) -> InboxSignal:
    return InboxSignal(
        TENANT, UUID(int=100 + seq), seq, kind, NOW - timedelta(seconds=age), version, key
    )


def test_coalesces_refresh_without_hiding_record_watermark() -> None:
    rows = (
        _signal(1, "org.changed", 8),
        _signal(10, "org.changed", 9),
        _signal(20, "org.changed", 11),
        _signal(30, "ontology.published", 4),
        _signal(40, "record.created", 1, "equipment", 60),
        _signal(50, "record.updated", 2, "equipment", 20),
        _signal(60, "record.deleted", 3, "orders", 1),
        _signal(70, "record.created", 1, "other"),
        _signal(80, "other.future", None),
    )
    plan = plan_refresh(STATE, rows, now=NOW)
    assert (
        plan.org is not None
        and plan.org.target_version == 11
        and plan.org.signals == (rows[1].event_id, rows[2].event_id)
    )
    assert plan.ontology is not None and plan.ontology.target_version == 4
    assert plan.ontology_mirrors == ("equipment",)
    equipment, orders = plan.objects
    assert equipment.mirror_due == NOW + timedelta(seconds=45)
    assert equipment.invalidate_epoch and equipment.signals == (rows[4].event_id, rows[5].event_id)
    assert orders.mirror_due is None and orders.invalidate_epoch
    assert plan.stale == (rows[0].event_id,) and plan.not_watched == (rows[7].event_id,)
    assert plan.unknown == (rows[8].event_id,)


def test_old_signal_still_waits_floor_and_empty_does_nothing() -> None:
    plan = plan_refresh(STATE, (_signal(100, "record.updated", 2, "equipment", 120),), now=NOW)
    assert plan.objects[0].mirror_due == NOW + timedelta(seconds=10)
    empty = plan_refresh(STATE, (), now=NOW)
    assert empty.org is None and empty.ontology is None and not empty.objects


@pytest.mark.parametrize("case", ["tenant", "duplicate", "seq", "missing", "clock"])
def test_invalid_persisted_projection_no_partial_plan(case: str) -> None:
    first = _signal(1, "org.changed", 9)
    second = _signal(2, "record.updated", 2, "equipment")
    if case == "tenant":
        second = replace(second, tenant=UUID(int=2))
    elif case == "duplicate":
        second = replace(second, event_id=first.event_id)
    elif case == "seq":
        second = replace(second, seq=1)
    elif case == "missing":
        second = replace(second, object_key=None)
    else:
        second = replace(second, occurred_at=NOW.replace(tzinfo=None))
    with pytest.raises(RefreshInvalid):
        plan_refresh(STATE, (first, second), now=NOW)
