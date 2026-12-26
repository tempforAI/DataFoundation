from collections.abc import Mapping
from typing import cast
from uuid import UUID, uuid4

import pytest

from datafoundation.bridge.client import BridgeError
from datafoundation.bridge.master_sync_sender import MasterRecordClient
from datafoundation.connect.master_sync.execution import UpstreamError
from datafoundation.connect.master_sync.target import target_factory


class Bound:
    fail = False

    async def ontology(self) -> dict[str, object]:
        if self.fail:
            raise BridgeError("retry_later", 429, 30)
        return {"seq": 1}

    async def upsert(
        self, key: str, match: str, records: tuple[Mapping[str, object], ...]
    ) -> dict[str, object]:
        if self.fail:
            raise BridgeError("permission_denied", 403)
        assert key == "item" and match == "$identity"
        return {"count": len(records)}


@pytest.mark.asyncio
async def test_bound_target_error_translation() -> None:
    tenant = uuid4()
    bound = Bound()

    async def factory(t: UUID) -> MasterRecordClient:
        if t != tenant:
            raise BridgeError("permission_denied", 403)
        return cast(MasterRecordClient, bound)

    get = target_factory(factory)
    client = await get(tenant)
    assert await client.ontology() == {"seq": 1}
    assert await client.upsert("item", "$identity", ({"x": 1},)) == {"count": 1}
    bound.fail = True
    with pytest.raises(UpstreamError) as caught:
        await client.ontology()
    assert caught.value.status == 429 and caught.value.retry_after == 30
    with pytest.raises(UpstreamError, match="permission_denied"):
        await client.upsert("item", "$identity", ({"x": 1},))
    with pytest.raises(UpstreamError, match="permission_denied"):
        await get(uuid4())


@pytest.mark.asyncio
async def test_managed_worker_target_translation_and_close() -> None:
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    from datafoundation.connect.master_sync.target import managed_target_factory

    tenant = uuid4()
    bound = Bound()
    closed = []

    @asynccontextmanager
    async def open_target(t: UUID) -> AsyncIterator[MasterRecordClient]:
        if t != tenant:
            raise BridgeError("permission_denied", 403)
        try:
            yield cast(MasterRecordClient, bound)
        finally:
            closed.append(t)

    factory = managed_target_factory(open_target)
    async with factory(tenant) as target:
        assert await target.ontology() == {"seq": 1}
        assert not closed
    assert closed == [tenant]
    bound.fail = True
    with pytest.raises(UpstreamError, match="permission_denied"):
        async with factory(tenant) as target:
            await target.upsert("item", "$identity", ({"x": 1},))
    assert closed == [tenant, tenant]
    with pytest.raises(UpstreamError, match="permission_denied"):
        async with factory(uuid4()):
            raise AssertionError("unreachable")
    assert closed == [tenant, tenant]
