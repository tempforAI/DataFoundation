"""Fresh pairing-generation and global scope authorization for bridge callers."""

from uuid import UUID

from datafoundation.bridge.paired_sso import PairedSso
from datafoundation.store import Database


async def current_pair_scope(db: Database, paired: PairedSso, required: frozenset[str]) -> bool:
    """Cached scopes are an early denial only; never grant from stale memory."""
    if paired.auth is not None:
        return await paired.auth.current_scopes(required)
    if not required <= set(paired.allowed) or not await paired.protocol.pairing_current():
        return False
    async with db.platform() as tx:
        return (
            await tx.fetchval(
                """SELECT EXISTS(SELECT 1 FROM df.zens_link WHERE id=1 AND state='paired'
                   AND client_id=$1 AND $2::text[] <@ scopes_allowed)""",
                UUID(paired.credentials[0]),
                sorted(required),
            )
            is True
        )
