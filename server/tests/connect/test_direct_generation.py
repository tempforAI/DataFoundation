"""Direct binding generation validity and original evidence retention."""

from __future__ import annotations

from typing import Any, cast
from uuid import UUID

import pytest

from datafoundation.connect.direct_generation import invalid_originals, original_discovery
from datafoundation.connect.native_identity import DatabaseIdentity, RelationIdentity
from datafoundation.store import Tx

TENANT, SOURCE, OLD = (UUID(int=i) for i in range(1, 4))


@pytest.mark.security
@pytest.mark.req("06:C-08")
def test_original_discovery_requires_exact_generation_and_canonical_id() -> None:
    current = {
        "schema": "public",
        "table": "orders",
        "config_version": 1,
        "discovery_id": str(OLD),
        "native_identity": RelationIdentity(DatabaseIdentity("123", 42), 5).bind(1).json(),
    }
    assert original_discovery(current, 1) == OLD
    for bad in (
        {"schema": "public", "table": "orders"},
        dict(current, config_version=2),
        dict(current, config_version=True),
        dict(current, discovery_id="not-uuid"),
        dict(current, discovery_id=OLD.hex),
        dict(current, schema=""),
        "invalid JSON",
    ):
        assert original_discovery(bad, 1) is None


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-08")
async def test_retained_original_must_match_pruned_evidence_supported() -> None:
    class Memory:
        rows: list[dict[str, Any]] = []

        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            assert args == (TENANT, [OLD])
            return self.rows

    mem = Memory()
    tx = cast(Tx, mem)
    assert not await invalid_originals(tx, TENANT, SOURCE, 1, set())
    assert not await invalid_originals(tx, TENANT, SOURCE, 1, {OLD})
    valid = {
        "id": OLD,
        "source_id": SOURCE,
        "config_version": 1,
        "status": "succeeded",
        "truncated": False,
    }
    mem.rows = [valid]
    assert not await invalid_originals(tx, TENANT, SOURCE, 1, {OLD})
    for bad in (
        dict(valid, source_id=UUID(int=99)),
        dict(valid, config_version=2),
        dict(valid, status="failed"),
        dict(valid, truncated=True),
    ):
        mem.rows = [bad]
        assert await invalid_originals(tx, TENANT, SOURCE, 1, {OLD}) == {OLD}
