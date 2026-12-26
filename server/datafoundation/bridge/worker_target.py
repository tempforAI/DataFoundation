"""Independent worker-owned, per-job installation-bound target."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

import httpx

from datafoundation.bridge.client import BridgeError
from datafoundation.bridge.master_sync_sender import MasterRecordClient, master_write_epoch
from datafoundation.bridge.paired_auth import PairedSsoError, load_paired_auth
from datafoundation.bridge.service_tokens import ServiceTokenCache
from datafoundation.config import Role, Settings
from datafoundation.store import Database, StoreError

log = logging.getLogger(__name__)
_NEEDED = frozenset({"ontology.read", "records.write"})
_GUARD_SECONDS = 5
_CLOSE_SECONDS = 5


@asynccontextmanager
async def worker_target(
    db: Database,
    settings: Settings,
    tenant: UUID,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> AsyncIterator[MasterRecordClient]:
    """One target per trusted claimed tenant job; no server cache or SSO.

    Transport injection is only for an explicit test peer. The normal caller
    supplies validated worker settings and a tenant from the claimed job,
    never a browser parameter or connection credential.
    """
    if settings.role is not Role.WORKER:
        raise BridgeError("permission_denied", 403)
    try:
        async with asyncio.timeout(_GUARD_SECONDS):
            epoch = await master_write_epoch(db, settings)
            auth = await load_paired_auth(db, settings, required=_NEEDED, transport=transport)
    except PairedSsoError as exc:
        # Origin mismatch, invalid seal, and malformed pairing configuration
        # are not transient HTTP or database failures: no retry until repaired.
        raise BridgeError("permission_denied", 403) from exc
    except (StoreError, TimeoutError) as exc:
        raise BridgeError("zens_unavailable") from exc
    if auth is None:
        raise BridgeError("permission_denied", 403)
    live = True
    try:
        try:
            async with asyncio.timeout(_GUARD_SECONDS):
                async with db.in_tenant(tenant) as tx:
                    row = await tx.fetchrow(
                        """SELECT i.installation_id,i.service_account_id
                           FROM df.zens_installations i JOIN df.tenants t ON t.id=i.tenant_id
                           WHERE i.tenant_id=$1 AND t.status='active' AND i.status='active'
                           AND $2::text[] <@ i.scopes
                           AND i.synced_at>clock_timestamp()-interval '15 minutes'""",
                        tenant,
                        sorted(_NEEDED),
                    )
                if row is None:
                    raise BridgeError("permission_denied", 403)
                installation = UUID(str(row["installation_id"]))
                account = UUID(str(row["service_account_id"]))
        except (StoreError, TimeoutError, KeyError, TypeError, ValueError) as exc:
            raise BridgeError("zens_unavailable") from exc

        async def guard() -> None:
            if not live:
                raise BridgeError("permission_denied", 403)
            try:
                async with asyncio.timeout(_GUARD_SECONDS):
                    if not await auth.current_scopes(_NEEDED):
                        raise BridgeError("permission_denied", 403)
                    async with db.in_tenant(tenant) as tx:
                        valid = await tx.fetchval(
                            """SELECT EXISTS(SELECT 1 FROM df.zens_installations i
                               JOIN df.tenants t ON t.id=i.tenant_id
                               WHERE i.tenant_id=$1 AND t.status='active' AND i.status='active'
                               AND i.installation_id=$2 AND i.service_account_id=$3
                               AND $4::text[] <@ i.scopes
                               AND i.synced_at>clock_timestamp()-interval '15 minutes')""",
                            tenant,
                            installation,
                            account,
                            sorted(_NEEDED),
                        )
                    if (
                        valid is not True
                        or not live
                        or await master_write_epoch(db, settings) != epoch
                    ):
                        raise BridgeError("permission_denied", 403)
            except (StoreError, TimeoutError) as exc:
                raise BridgeError("zens_unavailable") from exc

        await guard()
        credentials = ServiceTokenCache(
            auth.client,
            auth.verifier,
            auth.credentials,
            tenant_id=str(tenant),
            installation_id=str(installation),
            account_id=str(account),
        )
        yield MasterRecordClient(
            auth.client,
            credentials,
            auth.verifier,
            tenant=tenant,
            installation=installation,
            account=account,
            guard=guard,
        )
    finally:
        live = False
        try:
            async with asyncio.timeout(_CLOSE_SECONDS):
                await auth.aclose()
        except (TimeoutError, OSError, httpx.HTTPError):
            # Do not transform a committed remote write into a retryable
            # application failure solely because transport teardown failed.
            # The old capability is already invalidated and cannot be reused.
            log.warning("bridge.worker_target_close_failed")
