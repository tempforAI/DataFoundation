"""Bounded, ordinary-RLS expiry of logical agent result metadata (11 §5).

Watermarks are deliberately not result metadata: deleting them could reassign a
number to a different statement in a still-valid or subsequently resumed turn.
"""

from __future__ import annotations

import asyncio
import logging
from uuid import UUID

from datafoundation.store import Database, StoreError

log = logging.getLogger(__name__)
_BATCH = 5000
_INTERVAL = 300.0
_BACKLOG_INTERVAL = 30.0


async def cleanup_tenant_results(db: Database, tenant: UUID) -> int:
    async with db.in_tenant(tenant) as tx:
        locked = await tx.fetchval(
            "SELECT pg_try_advisory_xact_lock(hashtextextended($1,0))",
            f"agent_results_cleanup:{tenant}",
        )
        if not locked:
            return 0
        status = await tx.execute(
            """WITH expired AS (
              SELECT id FROM df.agent_results WHERE tenant_id=$1
              AND expires_at<=statement_timestamp() ORDER BY expires_at,id LIMIT $2
            ) DELETE FROM df.agent_results WHERE tenant_id=$1 AND id IN (SELECT id FROM expired)""",
            tenant,
            _BATCH,
        )
        return int(status.rsplit(" ", 1)[-1])


async def cleanup_expired_results(db: Database, stop: asyncio.Event) -> None:
    """Run on a real server even without an installed worker or paired tools."""
    while not stop.is_set():
        backlog = False
        try:
            async with asyncio.timeout(5), db.platform() as tx:
                tenants = await tx.fetch("SELECT id FROM df.list_tenants()")
            for row in tenants:
                if stop.is_set():
                    return
                try:
                    async with asyncio.timeout(2):
                        count = await cleanup_tenant_results(db, row["id"])
                    backlog |= count == _BATCH
                except (StoreError, TimeoutError):
                    log.warning("agent_results.cleanup_failed")
        except (StoreError, TimeoutError):
            log.warning("agent_results.cleanup_list_failed")
        try:
            await asyncio.wait_for(stop.wait(), _BACKLOG_INTERVAL if backlog else _INTERVAL)
        except TimeoutError:
            continue
