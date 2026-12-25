"""Pure exact lock-key, bigint representation and observation shape only."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from datafoundation.store.lake_write_lock import (
    AdvisoryBigintTag,
    ExclusiveLockObservation,
    LakeWriteLockUnavailable,
    PhysicalLockSession,
    RawLakeWriterKey,
    confirmed_exclusive,
    writer_wait_deadline,
)


def test_exact_raw_writer_key() -> None:
    tenant = UUID("12345678-abcd-4567-9876-123456789abc")
    assert RawLakeWriterKey(tenant, "orders_v1").name == (
        "lake:12345678-abcd-4567-9876-123456789abc:raw.orders_v1"
    )
    for name in ("orders.foo", "../orders", "raw.orders", "Orders", "df_internal", "a" * 64, ""):
        with pytest.raises(LakeWriteLockUnavailable):
            RawLakeWriterKey(tenant, name)
    with pytest.raises(LakeWriteLockUnavailable):
        RawLakeWriterKey(UUID(int=0), "orders")


@pytest.mark.parametrize(
    ("value", "class_id", "object_id"),
    [
        (0, 0, 0),
        (1 << 32, 1, 0),
        ((1 << 63) - 1, (1 << 31) - 1, (1 << 32) - 1),
        (-(1 << 63), 1 << 31, 0),
        (-1, (1 << 32) - 1, (1 << 32) - 1),
    ],
)
def test_signed_bigint_tag(value: int, class_id: int, object_id: int) -> None:
    tag = AdvisoryBigintTag(value)
    assert (tag.class_id, tag.object_id) == (class_id, object_id)


def test_lock_observation_matches_physical_session_and_bigint_scope() -> None:
    start = datetime(2025, 1, 1, tzinfo=UTC)
    session = PhysicalLockSession(42, 1234, start)
    tag = AdvisoryBigintTag(-1)
    observation = ExclusiveLockObservation(
        session, tag.class_id, tag.object_id, 1, "advisory", "ExclusiveLock", True
    )
    assert confirmed_exclusive(session, tag, (observation,))
    for bad in (
        replace(observation, session=replace(session, database_oid=43)),
        replace(observation, session=replace(session, pid=1235)),
        replace(
            observation, session=replace(session, backend_started_at=start + timedelta(seconds=1))
        ),
        replace(observation, class_id=1234),
        replace(observation, object_id=1234),
        replace(observation, object_sub_id=2),
        replace(observation, mode="ShareLock"),
        replace(observation, granted=False),
    ):
        assert not confirmed_exclusive(session, tag, (bad,))
    assert not confirmed_exclusive(session, tag, ())
    assert not confirmed_exclusive(session, tag, (observation, observation))


def test_wait_is_bounded_to_600_seconds() -> None:
    assert writer_wait_deadline(12.5) == 612.5
    assert writer_wait_deadline(12.5, 0.25) == 12.75
    for timeout in (0, -1, 600.01, float("inf"), float("nan"), True):
        with pytest.raises(LakeWriteLockUnavailable):
            writer_wait_deadline(12.5, timeout)
