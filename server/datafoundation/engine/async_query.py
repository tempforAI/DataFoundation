"""Process-local async snapshot query facade, not a public SQL gateway.

Only trusted, already-authorized rewritten SQL may enter this layer. Source
and lake operations, Arrow conversion and HTTP error mapping are separate.
"""

from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from typing import Any
from uuid import UUID

from .cache import EngineBusy, InstanceCache
from .factory import EngineUnavailable
from .file_views import FileBinding
from .query import QueryCanceled, QueryControl, QueryRows, read_bounded
from .query_io import TemporaryVisible


@dataclass(frozen=True)
class QueryContext:
    tenant_id: UUID
    generation: int
    query_id: UUID


class AsyncSnapshotEngine:
    """Bounded dedicated controller pool; native work retains its cache lease."""

    def __init__(
        self, cache: InstanceCache, *, controller_threads: int = 8, max_pending: int = 32
    ) -> None:
        if (
            type(controller_threads) is not int
            or type(max_pending) is not int
            or not 1 <= controller_threads <= max_pending <= 256
        ):
            raise ValueError("invalid snapshot query pool limits")
        self._cache = cache
        self._pid = os.getpid()
        self._pending_limit = max_pending
        self._executor = ThreadPoolExecutor(
            max_workers=controller_threads, thread_name_prefix="df-query-control"
        )
        self._active: dict[tuple[UUID, UUID], QueryControl] = {}
        self._lock = threading.Lock()
        self._closed = False

    def _check_process(self) -> None:
        if os.getpid() != self._pid:
            raise EngineUnavailable("engine query pool belongs to another process")

    @staticmethod
    def _key(ctx: QueryContext) -> tuple[UUID, UUID]:
        if (
            not isinstance(ctx.tenant_id, UUID)
            or not isinstance(ctx.query_id, UUID)
            or type(ctx.generation) is not int
            or ctx.generation < 0
        ):
            raise ValueError("invalid query context")
        return ctx.tenant_id, ctx.query_id

    def _admit(self, key: tuple[UUID, UUID]) -> QueryControl:
        with self._lock:
            if self._closed:
                raise EngineUnavailable("engine query pool closed")
            if key in self._active:
                raise EngineBusy("query already active")
            if len(self._active) >= self._pending_limit:
                raise EngineBusy("engine query queue full")
            control = QueryControl()
            self._active[key] = control
            return control

    def _complete(self, key: tuple[UUID, UUID], control: QueryControl) -> bool:
        canceled = control.finish()
        with self._lock:
            if self._active.get(key) is control:
                self._active.pop(key)
        return canceled

    async def query(
        self,
        ctx: QueryContext,
        sql: str,
        params: Sequence[Any] | Mapping[str, Any] = (),
        *,
        max_rows: int,
        timeout_s: float,
        visible: tuple[TemporaryVisible, ...] = (),
        max_bytes: int | None = None,
        files: tuple[FileBinding, ...] = (),
    ) -> QueryRows:
        self._check_process()
        key = self._key(ctx)
        control = self._admit(key)
        try:
            future = asyncio.get_running_loop().run_in_executor(
                self._executor,
                partial(
                    read_bounded,
                    self._cache,
                    ctx.tenant_id,
                    ctx.generation,
                    sql,
                    dict(params) if isinstance(params, Mapping) else tuple(params),
                    max_rows=max_rows,
                    timeout_s=timeout_s,
                    control=control,
                    visible=visible,
                    max_bytes=max_bytes,
                    files=files,
                ),
            )
        except BaseException:
            self._complete(key, control)
            raise

        def reap(done: asyncio.Future[QueryRows]) -> None:
            self._complete(key, control)
            if not done.cancelled():
                # A canceled HTTP caller no longer awaits this future.
                done.exception()

        try:
            result = await asyncio.shield(future)
        except asyncio.CancelledError:
            # Do not give up the active slot or native ownership while the
            # controller is still winding down; completion callback releases it.
            control.cancel()
            future.add_done_callback(reap)
            raise
        except Exception:
            if self._complete(key, control):
                raise QueryCanceled("query canceled") from None
            raise
        except BaseException:
            self._complete(key, control)
            raise
        if self._complete(key, control):
            raise QueryCanceled("query canceled")
        return result

    async def cancel(self, tenant_id: UUID, query_id: UUID) -> bool:
        self._check_process()
        if not isinstance(tenant_id, UUID) or not isinstance(query_id, UUID):
            return False
        with self._lock:
            control = self._active.get((tenant_id, query_id))
            if control is None:
                return False
        return control.cancel()

    @property
    def active_queries(self) -> int:
        self._check_process()
        with self._lock:
            return len(self._active)

    def close(self) -> None:
        """Stop admissions and request cancellation; cache owns native shutdown."""
        self._check_process()
        with self._lock:
            self._closed = True
            active = tuple(self._active.values())
        for control in active:
            control.cancel()
        self._executor.shutdown(wait=False)
