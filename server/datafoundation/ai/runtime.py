"""Truthful capability advertisement for the mounted catalog handler."""

from __future__ import annotations

from datafoundation.ai.errors import AiError
from datafoundation.ai.gateway import Gateway
from datafoundation.ai.gateway_factory import configured_gateway
from datafoundation.clock import SYSTEM_CLOCK, Clock
from datafoundation.config import Settings
from datafoundation.jobs.registry import Registry
from datafoundation.store import Database


def available_gateway(
    db: Database, settings: Settings, clock: Clock = SYSTEM_CLOCK
) -> Gateway | None:
    """Never silently use a fake provider for configured real external models."""
    try:
        return configured_gateway(db, settings, clock)
    except AiError as exc:
        if exc.code != "ai_disabled":
            raise
        return None


def mark_catalog(worker_id: str, registry: Registry) -> str:
    if registry.get("ai_catalog") is None:
        return worker_id
    host_pid, sep, suffix = worker_id.rpartition(":")
    if not sep:
        raise ValueError("invalid runtime worker ID")
    prefix, dash, tail = suffix.rpartition("-")
    marked = f"{prefix}-catalog-{tail}" if dash else f"catalog-{suffix}"
    return f"{host_pid}:{marked}"


async def catalog_available(db: Database, settings: Settings) -> bool:
    """A live, actual registered handler, not a settings or generic worker flag."""
    async with db.platform() as tx:
        available = await tx.fetchval(
            """SELECT EXISTS(
               SELECT 1 FROM df.df_worker_heartbeats
                WHERE beat_at>clock_timestamp()-interval '90 seconds'
                  AND ((role='worker'
                    AND split_part(worker_id,':',3) ~ '^(export-(audit-)?)?catalog-[0-9a-f]{8}$')
                  OR ($1 AND role='embedded'
                    AND split_part(worker_id,':',3)
                        ~ '^(embedded-export-(audit-)?)?catalog-[0-9a-f]{8}$')))""",
            bool(settings.jobs_embedded),
        )
    return available is True
