from datetime import UTC, datetime, timedelta
from typing import cast

import pytest

from datafoundation.policy.cache import BoundedCache, until_boundary, visible_cache
from datafoundation.policy.decision import PolicyError
from datafoundation.policy.repository import load_snapshot, load_snapshot_tx, new_snapshot_cache
from datafoundation.store import Database, Tx
from datafoundation.store.db import Row
from tests.policy.test_repository import FakeTx, T, U


def test_lru_weight_expiry_and_invalidation() -> None:
    clock = [0.0]
    cache: BoundedCache[str, str] = BoundedCache(
        max_entries=2, max_weight=3, ttl=60, now=lambda: clock[0]
    )
    cache.put("a", "value1")
    cache.put("b", "value2")
    assert cache.get("a") == "value1"
    cache.put("c", "value3", weight=2)
    assert cache.get("b") is None and cache.get("a") == "value1"
    assert cache.get("c") == "value3"
    cache.put("too-big", "x", weight=4)
    assert cache.get("too-big") is None
    clock[0] = 60
    assert cache.get("a") is None
    cache.put("x", "x", ttl=3)
    cache.put("y", "y")
    cache.discard_where(lambda key: key == "y")
    assert cache.get("y") is None and cache.get("x") == "x"
    clock[0] += 3
    assert cache.get("x") is None
    cache.clear()
    with pytest.raises(ValueError):
        BoundedCache(max_entries=0, max_weight=1, ttl=1)
    assert visible_cache() is not None
    now = datetime(2026, 12, 24, tzinfo=UTC)
    assert until_boundary(now, (None, now, now + timedelta(seconds=2))) == 2
    assert until_boundary(now, ()) == 600


class CountingTx(FakeTx):
    def __init__(self) -> None:
        super().__init__()
        self.catalog = 0

    async def fetch(self, sql: str, *args: object) -> list[Row]:
        if "df.datasets" in sql:
            self.catalog += 1
        return await super().fetch(sql, *args)


@pytest.mark.asyncio
async def test_cache_version_freshness_mutation_and_immutability() -> None:
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager
    from uuid import UUID

    class Db:
        def __init__(self) -> None:
            self.tx = CountingTx()

        @asynccontextmanager
        async def in_tenant(self, tenant: UUID) -> AsyncIterator[Tx]:
            assert tenant == T
            yield cast(Tx, self.tx)

    fake = Db()
    db = cast(Database, fake)
    cache = new_snapshot_cache()
    first = await load_snapshot(db, T, U, "web", cache=cache)
    assert fake.tx.catalog == 1
    # A downstream caller's mutation must not alter cached data.
    mutable = cast(dict[str, object], first.principal.attrs)
    mutable["code"] = "mutated"
    second = await load_snapshot(db, T, U, "web", cache=cache)
    assert second.principal.attrs["code"] == "d" and fake.tx.catalog == 1
    assert fake.tx.tenant is not None
    fake.tx.tenant = dict(fake.tx.tenant, policy_version=4)
    third = await load_snapshot(db, T, U, "web", cache=cache)
    assert third.principal.policy_version == 4 and fake.tx.catalog == 2
    # Transactional loader always bypasses the cache for uncommitted validation.
    await load_snapshot_tx(cast(Tx, fake.tx), T, U, "web")
    assert fake.tx.catalog == 3
    fake.tx.tenant = dict(fake.tx.tenant, fresh=False)
    with pytest.raises(PolicyError, match="organization unavailable"):
        await load_snapshot(db, T, U, "web", cache=cache)
    assert fake.tx.catalog == 3
