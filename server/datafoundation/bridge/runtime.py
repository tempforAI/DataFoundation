"""Post-listen pairing and installation/organisation reconciliation (14 §4)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import partial
from uuid import UUID

import httpx
from fastapi import FastAPI

from datafoundation.api.routes import validate_registry
from datafoundation.bridge.client import BridgeError, ZensClient
from datafoundation.bridge.current_pair import current_pair_scope
from datafoundation.bridge.master_sync_sender import MasterRecordClient, master_write_epoch
from datafoundation.bridge.org_snapshot import SnapshotError, fetch_snapshot, publish_snapshot
from datafoundation.bridge.paired_sso import PairedSso, PairedSsoError, load_paired_sso
from datafoundation.bridge.pairing import (
    PairingError,
    pair_once,
    parse_installations,
    sync_manifest,
)
from datafoundation.bridge.paths import Endpoint
from datafoundation.bridge.protocol import create_protocol_router
from datafoundation.bridge.service_tokens import ServiceTokenCache
from datafoundation.bridge.sso_routes import create_sso_router
from datafoundation.bridge.tokens import Unauthorized
from datafoundation.bridge.tools.service import Tools
from datafoundation.bridge.visible import VisibleError, list_visible
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Settings
from datafoundation.policy.cache import VisibleKey, visible_cache
from datafoundation.store import Database, StoreError
from datafoundation.tenancy.provision import (
    Installation,
    provision_tenant,
    resume_tenant,
    suspend_tenant,
)

log = logging.getLogger(__name__)
_CATALOG_NOTICE_BUDGET = 8
_CATALOG_NOTICE_RETRY_SECONDS = 300.0


def _belongs_to_tenant(key: VisibleKey, *, tenant: UUID) -> bool:
    return key[0] == tenant


def make_client(settings: Settings) -> ZensClient:
    return ZensClient(
        settings.zens_url,
        tls=ssl.create_default_context(cafile=str(settings.zens_ca_file or "") or None),
        allow_http=settings.deploy_mode == "single",
    )


async def installation_list(paired: PairedSso) -> tuple[tuple[UUID, Installation], ...]:
    result: list[tuple[UUID, Installation]] = []
    total: int | None = None
    while True:
        reply = await paired.client.request(
            Endpoint.INSTALLATIONS,
            basic=paired.credentials,
            params={"limit": "200", "offset": str(len(result))},
        )
        count = reply.get("total")
        if (
            type(count) is not int
            or not 0 <= count <= 100_000
            or (total is not None and total != count)
        ):
            raise PairingError()
        total = count
        page = parse_installations(reply.get("items"), paired.allowed)
        if len(page) != min(200, total - len(result)):
            raise PairingError()
        result.extend(page)
        if len(result) == total:
            if (
                len({x[0] for x in result}) != total
                or len({x[1].installation_id for x in result}) != total
                or len({x[1].service_account_id for x in result}) != total
            ):
                raise PairingError()
            return tuple(result)


@dataclass
class _TenantClient:
    installation: Installation
    client: ZensClient = field(repr=False)
    credentials: ServiceTokenCache = field(repr=False)


class BridgeRuntime:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        app: FastAPI,
        paired: PairedSso | None,
        *,
        make: Callable[[Settings], ZensClient] = make_client,
        visibility_now: Callable[[], float] = time.monotonic,
    ) -> None:
        self.db, self.settings, self.app, self.paired = db, settings, app, paired
        self._make = make
        self._tenants: dict[UUID, _TenantClient] = {}
        self._start = time.monotonic()
        self._attempts = 0
        self._callback_failures = 0
        self._pair_finished = False
        self._global_backoff_until = 0.0
        self._manifest_done = False
        self._refresh_lock = asyncio.Lock()
        self._catalog_tools: Tools | None = None
        self._catalog_announced: dict[UUID, tuple[UUID, UUID, str, bytes]] = {}
        self._catalog_retry: dict[UUID, tuple[UUID, UUID, str, float]] = {}
        self._catalog_budget = _CATALOG_NOTICE_BUDGET
        self._catalog_cursor = 0
        # Preserve an explicit protocol supplied by direct app factory tests.
        # Real startup and late pairing use include_verified_protocol exactly once.
        self._protocol_registered = any(
            getattr(route, "path", None) == "/zens/v1/mcp" for route in app.routes
        )
        self._visible_cache = visible_cache(
            ttl=float(settings.inherit_ttl_seconds), now=visibility_now
        )
        # A bound, instance-local DI callback for policy; no credentials leave bridge.
        self.app.state.policy_visibility = self.get_policy_visible
        if paired is not None and paired.lookup is not None:
            paired.lookup.configure(self.refresh)

    def include_verified_protocol(self, paired: PairedSso) -> None:
        """Install one actual paired protocol router with the available trusted tools."""
        if self._protocol_registered:
            return
        from datafoundation.bridge.tools.action import ActionPreview
        from datafoundation.bridge.tools.catalog import Catalog
        from datafoundation.bridge.tools.readers import ApiReader, SqlQuery
        from datafoundation.gateway.api_fetch import ApiFetch
        from datafoundation.gateway.assembly import QueryAssembly
        from datafoundation.gateway.service import QueryService

        query_service = getattr(self.app.state, "query_service", None)
        assembly = getattr(self.app.state, "query_assembly", None)
        callbacks = paired.protocol.action_callbacks
        api_ready = (
            isinstance(assembly, QueryAssembly)
            and assembly.service is query_service
            and assembly.runtime.api_projection_reserved_mib == 512
        )
        tools = Tools(
            self.db,
            clock=SYSTEM_CLOCK,
            visibility=self.get_policy_visible,
            sql_query=(
                SqlQuery(query_service, self.get_policy_visible)
                if isinstance(query_service, QueryService)
                else None
            ),
            api_fetch=(
                ApiReader(
                    ApiFetch(self.db, self.settings, self.get_policy_visible),
                    Catalog(self.db, SYSTEM_CLOCK, self.get_policy_visible),
                )
                if api_ready
                else None
            ),
            action_propose=ActionPreview(callbacks.actions) if callbacks is not None else None,
        )
        self.app.include_router(create_protocol_router(replace(paired.protocol, tools=tools)))
        validate_registry(self.app)
        self._protocol_registered = True
        self._catalog_tools = tools

    async def get_policy_visible(
        self,
        tenant: UUID,
        user: UUID,
        authz_version: int,
        object_key: str,
        match: str,
    ) -> tuple[bool, tuple[tuple[str, ...], ...], frozenset[str]]:
        """Use only the existing installation-specific client and validated service account."""
        if self.paired is None or "authz.check" not in self.paired.allowed:
            raise BridgeError("zens_unavailable")
        cached = self._tenants.get(tenant)
        if cached is None or "authz.check" not in cached.installation.scopes:
            raise BridgeError("zens_unavailable")
        async with self.db.in_tenant(tenant) as tx:
            active = await tx.fetchval(
                """SELECT EXISTS(SELECT 1 FROM df.tenants t
                    JOIN df.zens_installations i ON i.tenant_id=t.id
                    JOIN df.org_members m ON m.tenant_id=t.id
                    WHERE t.id=$1 AND t.status='active' AND t.org_authz_version=$2
                    AND i.status='active' AND i.installation_id=$3 AND i.service_account_id=$4
                    AND 'authz.check'=ANY(i.scopes) AND m.id=$5 AND m.status='active')""",
                tenant,
                authz_version,
                cached.installation.installation_id,
                cached.installation.service_account_id,
                user,
            )
        if not active:
            raise BridgeError("zens_unavailable")
        cache_key: VisibleKey = (
            tenant,
            user,
            authz_version,
            cached.installation.installation_id,
            cached.installation.service_account_id,
            self.paired.credentials[0],
            object_key,
            match,
        )
        try:
            async with asyncio.timeout(5):
                token = await cached.credentials.get()
                claims = await self.paired.protocol.verifier.service_account(
                    token,
                    tenant_id=str(tenant),
                    installation_id=str(cached.installation.installation_id),
                    account_id=str(cached.installation.service_account_id),
                )
                scope = claims.get("scope")
                if not isinstance(scope, str) or "authz.check" not in scope.split():
                    raise BridgeError("zens_unavailable")
                if self._tenants.get(tenant) is not cached:
                    raise BridgeError("zens_unavailable")
                hit = self._visible_cache.get(cache_key)
                if hit is not None:
                    return hit
                result = await list_visible(
                    cached.client, token, object_key, service=True, user=user, match=match
                )
        except (BridgeError, VisibleError, Unauthorized, TimeoutError) as exc:
            raise BridgeError("zens_unavailable") from exc
        if result.authz_version != authz_version or self._tenants.get(tenant) is not cached:
            raise BridgeError("zens_unavailable")
        values = tuple((x,) if isinstance(x, str) else x for x in result.values)
        if len(values) > int(self.settings.inherit_max_keys):
            raise BridgeError("inherit_set_too_large")
        payload = result.unrestricted, values, frozenset(result.hidden_properties)
        self._visible_cache.put(cache_key, payload, weight=max(1, len(values)))
        return payload

    async def master_target(self, tenant: UUID) -> MasterRecordClient:
        """Bound target factory for an authenticated tenant-owned system job."""
        paired = self.paired
        cached = self._tenants.get(tenant)
        needed = frozenset({"ontology.read", "records.write"})
        if (
            paired is None
            or cached is None
            or not needed <= set(paired.allowed)
            or not needed <= set(cached.installation.scopes)
        ):
            raise BridgeError("permission_denied", 403)

        epoch = await master_write_epoch(self.db, self.settings)

        async def guard() -> None:
            if self._tenants.get(tenant) is not cached or not await self._paired_scope_current(
                paired, needed
            ):
                raise BridgeError("permission_denied", 403)
            async with self.db.in_tenant(tenant) as tx:
                valid = await tx.fetchval(
                    """SELECT EXISTS(SELECT 1 FROM df.tenants t JOIN df.zens_installations i
                         ON i.tenant_id=t.id WHERE t.id=$1 AND t.status='active'
                         AND i.status='active' AND i.installation_id=$2
                         AND i.service_account_id=$3
                         AND ARRAY['ontology.read','records.write']::text[] <@ i.scopes
                         AND i.synced_at > clock_timestamp()-interval '15 minutes')""",
                    tenant,
                    cached.installation.installation_id,
                    cached.installation.service_account_id,
                )
            if (
                valid is not True
                or self._tenants.get(tenant) is not cached
                or await master_write_epoch(self.db, self.settings) != epoch
            ):
                raise BridgeError("permission_denied", 403)

        await guard()
        return MasterRecordClient(
            cached.client,
            cached.credentials,
            paired.protocol.verifier,
            tenant=tenant,
            installation=cached.installation.installation_id,
            account=cached.installation.service_account_id,
            guard=guard,
        )

    async def aclose(self) -> None:
        self._visible_cache.clear()
        for value in self._tenants.values():
            await value.client.aclose()
        if self.paired is not None:
            await self.paired.aclose()

    async def pair_step(self) -> float:
        if self.paired is not None or self._pair_finished:
            return 60
        try:
            recovered = await load_paired_sso(self.db, self.settings)
            if recovered is None:
                client = self._make(self.settings)
                try:
                    await pair_once(self.db, self.settings, client)
                finally:
                    await client.aclose()
                recovered = await load_paired_sso(self.db, self.settings)
            if recovered is not None:
                self.paired = recovered
                if recovered.lookup is not None:
                    recovered.lookup.configure(self.refresh)
                self.app.include_router(create_sso_router(recovered.flow))
                self.include_verified_protocol(recovered)
                return 0
            # No code / lock held / terminal state: poll without consuming another code.
            return 60
        except BridgeError as exc:
            self._attempts += 1
            if exc.code == "callback_unreachable":
                self._callback_failures += 1
                if self._callback_failures >= 3:
                    self._pair_finished = True
                return 30
            transient = exc.code in {"transport_failure", "retry_later"} or (
                exc.status is not None and 500 <= exc.status < 600
            )
            if not transient or time.monotonic() - self._start >= 900:
                self._pair_finished = True
            return max(float(min(60, 2 ** min(self._attempts - 1, 6))), exc.retry_after or 0)
        except (PairingError, PairedSsoError, OSError, ValueError):
            self._pair_finished = True
            return 60

    async def _reconcile(self, tenant: UUID, install: Installation, paired: PairedSso) -> None:
        async with self.db.in_tenant(tenant) as tx:
            current = await tx.fetchrow(
                "SELECT status,suspended_reason FROM df.tenants WHERE id=$1", tenant
            )
        if install.status != "active":
            self._visible_cache.discard_where(partial(_belongs_to_tenant, tenant=tenant))
            existing = self._tenants.pop(tenant, None)
            if existing is not None:
                await existing.client.aclose()
            if current is not None:
                await provision_tenant(self.db, tenant, install)
                if current["suspended_reason"] != "operator" and current["status"] != "suspended":
                    reason = (
                        "installation_revoked"
                        if install.status == "revoked"
                        else "installation_disabled"
                    )
                    await suspend_tenant(self.db, tenant, reason, SYSTEM_CLOCK)
            return
        await provision_tenant(self.db, tenant, install)
        if current is not None and current["status"] == "suspended":
            if current["suspended_reason"] == "operator":
                return
        if "org.read" not in install.scopes:
            if current is not None and current["status"] == "suspended":
                await resume_tenant(self.db, tenant, automatic=True)
            return
        cached = self._tenants.get(tenant)
        if cached is None or cached.installation != install:
            self._visible_cache.discard_where(partial(_belongs_to_tenant, tenant=tenant))
            if cached is not None:
                await cached.client.aclose()
            client = self._make(self.settings)
            cached = _TenantClient(
                install,
                client,
                ServiceTokenCache(
                    client,
                    paired.protocol.verifier,
                    paired.credentials,
                    tenant_id=str(tenant),
                    installation_id=str(install.installation_id),
                    account_id=str(install.service_account_id),
                ),
            )
            self._tenants[tenant] = cached
        try:
            try:
                token = await cached.credentials.get()
            except BridgeError as exc:
                if exc.code != "extension_disabled":
                    raise
                token = await cached.credentials.get(recovery_probe=True)
            version = await cached.client.request(Endpoint.ORG_VERSION, bearer=token)
        except BridgeError as exc:
            if exc.code == "extension_disabled":
                if current is None or current["status"] != "suspended":
                    await suspend_tenant(self.db, tenant, "installation_disabled", SYSTEM_CLOCK)
            raise
        if current is not None and current["status"] == "suspended":
            await resume_tenant(self.db, tenant, automatic=True)
        if type(version.get("authz_version")) is not int or not isinstance(
            version.get("timezone"), str
        ):
            raise SnapshotError()
        async with self.db.in_tenant(tenant) as tx:
            previous = await tx.fetchrow(
                "SELECT authz_version,timezone FROM df.org_snapshots WHERE tenant_id=$1", tenant
            )
        if (
            previous is not None
            and previous["authz_version"] == version["authz_version"]
            and previous["timezone"] == version["timezone"]
        ):
            async with self.db.in_tenant(tenant) as tx:
                refreshed = await tx.fetchval(
                    """UPDATE df.org_snapshots SET synced_at=clock_timestamp()
                       WHERE tenant_id=$1 AND authz_version=$2 AND timezone=$3
                         AND EXISTS(SELECT 1 FROM df.zens_installations i
                            WHERE i.tenant_id=$1 AND i.installation_id=$4 AND i.status='active')
                       RETURNING true""",
                    tenant,
                    version["authz_version"],
                    version["timezone"],
                    install.installation_id,
                )
                if refreshed:
                    await tx.execute(
                        "UPDATE df.tenants SET org_synced_at=clock_timestamp() WHERE id=$1", tenant
                    )
            return
        snapshot = await fetch_snapshot(cached.client, cached.credentials)
        await publish_snapshot(self.db, tenant, install.installation_id, snapshot)

    async def _paired_scope_current(self, paired: PairedSso, needed: frozenset[str]) -> bool:
        return self.paired is paired and await current_pair_scope(self.db, paired, needed)

    def _forget_catalog_notice(self, tenant: UUID) -> None:
        self._catalog_announced.pop(tenant, None)
        self._catalog_retry.pop(tenant, None)

    async def _notify_tools_changed(
        self, tenant: UUID, install: Installation, paired: PairedSso
    ) -> None:
        """Notify after the actual installation reconciliation has committed."""
        tools = self._catalog_tools
        if (
            tools is None
            or install.status != "active"
            or "agent.tools" not in install.scopes
            or "agent.tools" not in paired.allowed
        ):
            self._forget_catalog_notice(tenant)
            return
        identity = (install.installation_id, install.service_account_id, paired.credentials[0])
        retry = self._catalog_retry.get(tenant)
        if self._catalog_budget <= 0 or (
            retry is not None and retry[:3] == identity and time.monotonic() < retry[3]
        ):
            return

        async def current() -> bool:
            if not await self._paired_scope_current(paired, frozenset({"agent.tools"})):
                return False
            async with self.db.in_tenant(tenant) as tx:
                return bool(
                    await tx.fetchval(
                        """SELECT EXISTS(SELECT 1 FROM df.tenants t JOIN df.zens_installations i
                        ON i.tenant_id=t.id WHERE t.id=$1 AND t.status='active'
                        AND i.status='active' AND i.installation_id=$2 AND i.service_account_id=$3
                        AND 'agent.tools'=ANY(i.scopes) AND i.scopes @> $4::text[]
                        AND i.scopes <@ $4::text[]
                        AND i.synced_at > clock_timestamp()-interval '15 minutes')""",
                        tenant,
                        install.installation_id,
                        install.service_account_id,
                        list(install.scopes),
                    )
                )

        # Actual installed router catalogue, including schemas and description
        # changes; no notification from an incoming GET, arbitrary data change
        # or uninstalled test route. Only a committed digest is remembered.
        items = await tools.list(tenant, install.installation_id)
        if not items:
            self._forget_catalog_notice(tenant)
            return
        digest = hashlib.sha256(
            json.dumps(
                items,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode()
        ).digest()
        signature = (
            install.installation_id,
            install.service_account_id,
            paired.credentials[0],
            digest,
        )
        if self._catalog_announced.get(tenant) == signature:
            return
        self._catalog_budget -= 1

        # A separate short origin-bound client avoids making notification
        # failure disable the existing organization/visibility client. No
        # database transaction spans the token exchange or notification.
        try:
            async with asyncio.timeout(5):
                if not await current():
                    return
                client = self._make(self.settings)
                try:
                    credentials = ServiceTokenCache(
                        client,
                        paired.protocol.verifier,
                        paired.credentials,
                        tenant_id=str(tenant),
                        installation_id=str(install.installation_id),
                        account_id=str(install.service_account_id),
                    )
                    token = await credentials.get()
                    claims = await paired.protocol.verifier.service_account(
                        token,
                        tenant_id=str(tenant),
                        installation_id=str(install.installation_id),
                        account_id=str(install.service_account_id),
                    )
                    scope = claims.get("scope")
                    if not isinstance(scope, str) or "agent.tools" not in scope.split():
                        raise BridgeError("permission_denied", 403)
                    if not await current():
                        return
                    await client.request(Endpoint.TOOLS_CHANGED, bearer=token, body={})
                    if not await current():
                        return
                finally:
                    await client.aclose()
        except (
            BridgeError,
            Unauthorized,
            StoreError,
            TimeoutError,
            OSError,
            ValueError,
            httpx.HTTPError,
        ) as exc:
            retry_after = exc.retry_after if isinstance(exc, BridgeError) else None
            self._catalog_retry[tenant] = (
                *identity,
                time.monotonic() + max(_CATALOG_NOTICE_RETRY_SECONDS, retry_after or 0),
            )
            # Keep the previous digest, never claim successful notice on a
            # failed HTTP response. The next bounded refresh can retry.
            log.warning("bridge.tools_changed_failed", extra={"tenant_id": str(tenant)})
            return
        self._catalog_announced[tenant] = signature
        self._catalog_retry.pop(tenant, None)

    async def _missing(self, present: set[UUID], *, remote_disabled: bool = False) -> None:
        for tenant in (self._catalog_announced.keys() | self._catalog_retry.keys()) - present:
            self._forget_catalog_notice(tenant)
        async with self.db.platform() as tx:
            tenants = await tx.fetch("SELECT id,status FROM df.list_tenants()")
        for row in tenants:
            tenant = row["id"]
            if tenant in present:
                continue
            self._visible_cache.discard_where(partial(_belongs_to_tenant, tenant=tenant))
            existing = self._tenants.pop(tenant, None)
            if existing is not None:
                await existing.client.aclose()
            async with self.db.in_tenant(tenant) as tx:
                local = await tx.fetchrow(
                    "SELECT status,suspended_reason FROM df.tenants WHERE id=$1", tenant
                )
                if local is None:
                    continue
                if not remote_disabled:
                    await tx.execute(
                        """UPDATE df.zens_installations SET status='revoked',
                           synced_at=clock_timestamp() WHERE tenant_id=$1""",
                        tenant,
                    )
            if local["status"] != "suspended":
                await suspend_tenant(
                    self.db,
                    tenant,
                    "installation_disabled" if remote_disabled else "installation_revoked",
                    SYSTEM_CLOCK,
                )

    async def refresh(self) -> None:
        async with self._refresh_lock:
            await self._refresh_once()

    async def _refresh_once(self) -> None:
        paired = self.paired
        if (
            paired is None
            or time.monotonic() < self._global_backoff_until
            or not await paired.protocol.pairing_current()
        ):
            return
        try:
            rows = await installation_list(paired)
        except BridgeError as exc:
            if exc.status in (401, 403):
                self._global_backoff_until = time.monotonic() + 300
                await self._missing(set(), remote_disabled=True)
                return
            raise
        if not await paired.protocol.pairing_current():
            return
        await self._missing({tenant for tenant, _ in rows})
        eligible: list[tuple[UUID, Installation]] = []
        for tenant, install in rows:
            if not await paired.protocol.pairing_current():
                return
            try:
                await self._reconcile(tenant, install, paired)
            except (BridgeError, SnapshotError, StoreError):
                continue
            if install.status != "active" or "agent.tools" not in install.scopes:
                self._forget_catalog_notice(tenant)
            else:
                eligible.append((tenant, install))
        # Actual post-commit changes are notified with a bounded, round-robin
        # budget. First successful local observation (including process restart)
        # invalidates remote cache once; unchanged digests do not send.
        self._catalog_budget = _CATALOG_NOTICE_BUDGET
        if eligible:
            start = self._catalog_cursor % len(eligible)
            for offset in range(len(eligible)):
                index = (start + offset) % len(eligible)
                tenant, install = eligible[index]
                if not await paired.protocol.pairing_current():
                    return
                try:
                    await self._notify_tools_changed(tenant, install, paired)
                except (BridgeError, StoreError):
                    pass
                if self._catalog_budget <= 0:
                    self._catalog_cursor = (index + 1) % len(eligible)
                    break

    async def submit_manifest(self) -> None:
        if self._manifest_done or self.paired is None:
            return
        try:
            await sync_manifest(self.db, self.settings, self.paired.client, self.paired.credentials)
        except BridgeError as exc:
            if exc.status is not None and 400 <= exc.status < 500 and exc.status != 429:
                self._manifest_done = True
            return
        except PairingError:
            self._manifest_done = True
            return
        self._manifest_done = True

    async def run(self, stop: asyncio.Event, listening: Callable[[], bool]) -> None:
        while not stop.is_set() and not listening():
            try:
                await asyncio.wait_for(stop.wait(), timeout=0.1)
            except TimeoutError:
                pass
        while not stop.is_set():
            delay = 60.0
            try:
                if self.paired is None:
                    delay = await self.pair_step()
                if self.paired is not None:
                    await self.submit_manifest()
                    await self.refresh()
                    delay = 60
            except (BridgeError, PairingError, StoreError):
                pass
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except TimeoutError:
                pass
