"""Bounded tenant-RLS reservation recovery, reusable by daily retention."""

from __future__ import annotations

from datafoundation.store import Tx


async def recover_reservations(tx: Tx) -> int:
    """Mark expired active admissions uncertain; delete only outside all budget windows.

    Caller supplies an ordinary tenant transaction. No platform bypass, no
    actual usage fabrication, and no release of uncertain current month/day spend.
    """
    await tx.execute(
        """UPDATE df.ai_usage_reservations SET status='uncertain' WHERE id IN (
             SELECT id FROM df.ai_usage_reservations WHERE status='active'
             AND expires_at <= clock_timestamp()
             ORDER BY expires_at LIMIT 1000 FOR UPDATE SKIP LOCKED)"""
    )
    count = await tx.fetchval(
        """WITH removed AS (
             DELETE FROM df.ai_usage_reservations WHERE id IN (
               SELECT id FROM df.ai_usage_reservations
               WHERE expires_at <= clock_timestamp()
               AND created_at < clock_timestamp()-interval '33 days'
               ORDER BY created_at LIMIT 1000 FOR UPDATE SKIP LOCKED)
             RETURNING id
           ) SELECT count(*) FROM removed"""
    )
    if type(count) is not int or count < 0:
        raise ValueError("invalid reservation cleanup count")
    return count
