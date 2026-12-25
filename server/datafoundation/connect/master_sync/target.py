"""Translate the trusted bridge's sanitized errors into master sync retry decisions."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from uuid import UUID

from datafoundation.bridge.client import BridgeError
from datafoundation.bridge.master_sync_sender import MasterRecordClient
from datafoundation.connect.master_sync.execution import UpstreamError


def _upstream(error: BridgeError) -> UpstreamError:
    return UpstreamError(error.status, error.code, error.retry_after)


class BoundTarget:
    def __init__(self, target: MasterRecordClient) -> None:
        self._target = target

    async def ontology(self) -> Mapping[str, object]:
        try:
            return await self._target.ontology()
        except BridgeError as exc:
            raise _upstream(exc) from None

    async def upsert(
        self,
        object_key: str,
        match: str,
        records: tuple[Mapping[str, object], ...],
    ) -> Mapping[str, object]:
        try:
            return await self._target.upsert(object_key, match, records)
        except BridgeError as exc:
            raise _upstream(exc) from None

    async def after_commit(self) -> None:
        try:
            await self._target.after_commit()
        except BridgeError as exc:
            raise _upstream(exc) from None


def target_factory(
    factory: Callable[[UUID], Awaitable[MasterRecordClient]],
) -> Callable[[UUID], Awaitable[BoundTarget]]:
    async def get(tenant: UUID) -> BoundTarget:
        try:
            return BoundTarget(await factory(tenant))
        except BridgeError as exc:
            raise _upstream(exc) from None

    return get


def managed_target_factory(
    factory: Callable[[UUID], AbstractAsyncContextManager[MasterRecordClient]],
) -> Callable[[UUID], AbstractAsyncContextManager[BoundTarget]]:
    """Translate worker entry/call/exit errors without taking over client ownership."""

    @asynccontextmanager
    async def get(tenant: UUID) -> AsyncIterator[BoundTarget]:
        try:
            async with factory(tenant) as target:
                yield BoundTarget(target)
        except BridgeError as exc:
            raise _upstream(exc) from None

    return get
