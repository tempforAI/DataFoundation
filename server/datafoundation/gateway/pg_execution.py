"""Execute one already rewritten logical PostgreSQL dataset through one reserved slot."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from datafoundation.config import Settings
from datafoundation.connect.postgres_attach import AttachUnavailable, PreparedPostgres
from datafoundation.connect.postgres_guard import (
    prepare_guarded,
    source_fallback_ms,
    verify_guarded_current,
)
from datafoundation.engine.async_query import AsyncSnapshotEngine, QueryContext
from datafoundation.engine.factory import EngineUnavailable
from datafoundation.engine.federated import FederatedRuntime, FederatedSlot
from datafoundation.engine.query import QueryCanceled, QueryRows
from datafoundation.engine.query_io import TemporaryVisible
from datafoundation.store import Database

from .registry import MountedCatalog, PostgresBinding
from .rewrite import GatewayError, Rewritten


def single_postgres(mounted: MountedCatalog, plan: Rewritten) -> PostgresBinding | None:
    remote = [
        mounted.entries[key].postgres
        for key in plan.datasets
        if mounted.entries[key].postgres is not None
    ]
    if not remote:
        return None
    if len(remote) != 1 or len(plan.datasets) != 1:
        raise GatewayError("statement_not_allowed", "mixed source federation unavailable")
    return remote[0]


async def _prepare(
    db: Database,
    settings: Settings,
    binding: PostgresBinding,
    canceled: asyncio.Event,
    slot: FederatedSlot,
    timeout_s: float,
) -> PreparedPostgres:
    task = asyncio.create_task(
        prepare_guarded(
            db,
            settings,
            binding.tenant,
            binding.source,
            binding.version,
            binding.dataset,
            timeout_s=timeout_s,
        )
    )
    cancel = asyncio.create_task(canceled.wait())
    try:
        done, _ = await asyncio.wait((task, cancel), return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            receipt = task.result()
            if receipt.guard is not None:
                slot.adopt_guard(receipt.guard)
            return receipt
        raise QueryCanceled("query canceled")
    except BaseException:
        if not task.done():
            task.cancel()
        outcome = (await asyncio.gather(task, return_exceptions=True))[0]
        if isinstance(outcome, PreparedPostgres):
            outcome.discard()
            if outcome.guard is not None and not slot.owns_guard(outcome.guard):
                try:
                    slot.adopt_guard(outcome.guard)
                except EngineUnavailable:
                    # Runtime has closed; no new source admission is possible.
                    await outcome.guard.close()
        raise
    finally:
        cancel.cancel()


async def run_postgres(
    db: Database,
    settings: Settings,
    runtime: FederatedRuntime,
    binding: PostgresBinding,
    ctx: QueryContext,
    plan: Rewritten,
    *,
    canceled: asyncio.Event,
    on_engine: Callable[[AsyncSnapshotEngine], None],
    timeout_s: float,
    max_bytes: int,
) -> tuple[QueryRows, PreparedPostgres]:
    if binding.tenant != ctx.tenant_id or len(plan.datasets) != 1 or canceled.is_set():
        raise QueryCanceled("query canceled") if canceled.is_set() else AttachUnavailable()
    slot = runtime.claim(ctx)
    prepared: PreparedPostgres | None = None
    adopted = False
    success = False
    try:
        prepared = await _prepare(db, settings, binding, canceled, slot, timeout_s)
        b = prepared.binding
        if (
            b.native_identity != binding.native_identity
            or prepared.guard is None
            or (b.tenant, b.source, b.dataset, b.version)
            != (binding.tenant, binding.source, binding.dataset, binding.version)
        ):
            raise AttachUnavailable()
        effective = (source_fallback_ms(prepared) - 5000) / 1000
        if effective > timeout_s:
            raise AttachUnavailable()
        if canceled.is_set():
            raise QueryCanceled("query canceled")
        engine = slot.start(prepared)
        adopted = True
        on_engine(engine)
        rows = await engine.query(
            ctx,
            plan.sql,
            plan.parameters,
            max_rows=plan.max_rows,
            timeout_s=effective,
            max_bytes=max_bytes,
            visible=tuple(TemporaryVisible(rel.name, rel.keys) for rel in plan.visible_relations),
        )
        await verify_guarded_current(db, settings, prepared)
        success = True
        return rows, prepared
    finally:
        try:
            if prepared is not None and not adopted:
                prepared.discard()
                if prepared.guard is not None and not slot.owns_guard(prepared.guard):
                    await prepared.guard.close()
        finally:
            closed = await slot.finish_async()
            if success and not closed:
                raise EngineUnavailable("federated cleanup incomplete")
