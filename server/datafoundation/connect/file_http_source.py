"""RLS source registry for file containers and declarative HTTP endpoints.

Database-source lifecycle remains in P1-11. This module never returns a
credential or unfiltered upstream record from its management interface.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID, uuid4

from datafoundation.clock import SYSTEM_CLOCK, Clock
from datafoundation.config import Secret, Settings
from datafoundation.connect import repository
from datafoundation.connect.credentials import (
    CredentialEpoch,
    credential_ring,
    read_credential_epoch,
)
from datafoundation.connect.egress import (
    EgressDenied,
    EgressPolicy,
    Rule,
    pin_target,
    policy_from_settings,
)
from datafoundation.connect.http.credentials import seal_slots, unseal_slots
from datafoundation.connect.http.datasets import register_endpoints
from datafoundation.connect.http.reader import Reader
from datafoundation.connect.http.spec import validate_spec
from datafoundation.connect.http.transport import HttpFailure, checked_url, origin
from datafoundation.connect.postgres import ProbeResult
from datafoundation.connect.repository import (
    SourceConflict,
    _write,
    require_verified_for_enable,
)
from datafoundation.connect.service import (
    SourceService,
    SourceView,
    _active,
    _feature,
    _fingerprint,
    _impact,
    _row,
)
from datafoundation.connect.source import _RESERVED
from datafoundation.policy.decision import PolicyError
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Database, Tx
from datafoundation.store.sealing import DecryptError, Sealed
from datafoundation.tenancy.principal import Principal


@dataclass(frozen=True)
class SourceDefinition:
    key: str
    name: str
    kind: Literal["file", "http_api"]
    config: dict[str, Any]
    description: str = ""
    allow_actions: bool = False
    max_concurrency: int = 2

    def __post_init__(self) -> None:
        if (
            not re.fullmatch(r"[a-z][a-z0-9_]{1,31}", self.key)
            or self.key in _RESERVED
            or self.key.startswith("src_")
            or not 1 <= len(self.name) <= 50
            or self.name != self.name.strip()
            or len(self.description) > 500
            or type(self.allow_actions) is not bool
            or type(self.max_concurrency) is not int
            or not 1 <= self.max_concurrency <= 16
            or self.kind not in ("file", "http_api")
        ):
            raise SourceConflict("validation_failed")
        if self.kind == "file" and (self.config or self.allow_actions):
            raise SourceConflict("validation_failed")
        if self.kind == "http_api":
            validate_spec(self.config)
        object.__setattr__(self, "config", copy.deepcopy(self.config))


def _expected_slots(spec: dict[str, Any]) -> frozenset[str]:
    auth = spec["auth"]
    return frozenset() if auth["type"] == "none" else frozenset({auth["secret"]})


async def _load_slots(
    tx: Tx,
    tenant: UUID,
    source: UUID,
    version: int,
    master: Secret,
    spec: dict[str, Any],
    *,
    previous: Secret | None = None,
) -> dict[str, Secret]:
    expected = _expected_slots(spec)
    if not expected:
        return {}
    row = await tx.fetchrow(
        """SELECT c.kek_id,c.wrapped_dek,c.dek_nonce,c.nonce,c.ciphertext
        FROM df.sources s JOIN df.sealed_secrets c ON c.tenant_id=s.tenant_id
        AND c.owner_id=s.id AND c.owner_kind='source_credential'
        AND c.version=s.credential_version
        WHERE s.id=$1 AND s.tenant_id=$2 AND s.credential_version=$3
        AND s.type='http_api' AND s.lifecycle<>'deleted'""",
        source,
        tenant,
        version,
    )
    if row is None:
        raise SourceConflict("credential_missing")
    try:
        sealed = Sealed(
            row["kek_id"], row["wrapped_dek"], row["dek_nonce"], row["nonce"], row["ciphertext"]
        )
        ring = await credential_ring(tx, master, previous)
        slots = unseal_slots(ring, tenant, source, version, sealed)
    except DecryptError:
        raise SourceConflict("credential_missing") from None
    if frozenset(slots) != expected:
        raise SourceConflict("credential_missing")
    return slots


async def http_credential_epoch(
    tx: Tx, master: Secret, previous: Secret | None, spec: dict[str, Any]
) -> CredentialEpoch | None:
    if not _expected_slots(spec):
        return None
    try:
        return await read_credential_epoch(tx, master, previous)
    except DecryptError:
        raise SourceConflict("credential_missing") from None


async def _seal_slots_for_write(
    tx: Tx,
    settings: Settings,
    tenant: UUID,
    source: UUID,
    version: int,
    slots: dict[str, Secret],
) -> Sealed:
    try:
        ring = await credential_ring(
            tx, settings.master_key, settings.master_key_previous, for_write=True
        )
        return seal_slots(ring, tenant, source, version, slots)
    except DecryptError:
        raise SourceConflict("credential_missing") from None


class FileHttpSources:
    def __init__(self, db: Database, settings: Settings, *, clock: Clock = SYSTEM_CLOCK) -> None:
        self.db, self.settings, self.clock = db, settings, clock
        self._sources = SourceService(
            db,
            settings.master_key,
            policy_from_settings(settings),
            previous=settings.master_key_previous,
        )

    async def _creation_permission(self, tx: Tx, principal: Principal) -> None:
        await _active(tx, principal)
        await _feature(tx, principal)
        try:
            await load_snapshot_tx(tx, principal.tenant_id, principal.user_id, "web")
        except PolicyError:
            raise SourceConflict("permission_denied") from None

    async def _policy(self, tx: Tx) -> EgressPolicy:
        rows = await tx.fetch(
            """SELECT kind,host,cidr::text FROM df.tenant_egress_rules
                WHERE expires_at IS NULL OR expires_at>clock_timestamp() ORDER BY id"""
        )
        return policy_from_settings(
            self.settings,
            platform_allow=tuple(
                Rule.parse(r["host"] or r["cidr"]) for r in rows if r["kind"] == "allow"
            ),
            platform_restrict=tuple(
                Rule.parse(r["host"] or r["cidr"]) for r in rows if r["kind"] == "restrict"
            ),
        )

    async def create(
        self,
        principal: Principal,
        definition: SourceDefinition,
        slots: dict[str, Secret] | None = None,
    ) -> SourceView:
        slots = dict(slots or {})
        if definition.kind == "file" and slots:
            raise SourceConflict("validation_failed")
        if definition.kind == "http_api" and frozenset(slots) != _expected_slots(definition.config):
            raise SourceConflict("credential_missing")
        # Validate declared destinations without contacting any HTTP endpoint.
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._creation_permission(tx, principal)
            policy = await self._policy(tx)
        if definition.kind == "http_api":
            addresses = [definition.config["base_url"]]
            if definition.config["auth"]["type"] == "oauth2_client_credentials":
                addresses.append(definition.config["auth"]["token_url"])
            for address in addresses:
                _, host, port = origin(checked_url(address))
                try:
                    await pin_target(policy, host, port)
                except EgressDenied as exc:
                    if exc.category != "dns_failed":
                        raise SourceConflict("egress_blocked") from None
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._creation_permission(tx, principal)
            await tx.fetchval(
                "SELECT id FROM df.tenants WHERE id=$1 FOR UPDATE", principal.tenant_id
            )
            if (
                await tx.fetchval("SELECT count(*) FROM df.sources WHERE lifecycle<>'deleted'")
                >= 50
            ):
                raise SourceConflict("permission_denied")
            if await tx.fetchval(
                "SELECT EXISTS(SELECT 1 FROM df.sources WHERE key=$1)", definition.key
            ):
                raise SourceConflict("source_key_taken")
            if await tx.fetchval(
                "SELECT EXISTS(SELECT 1 FROM df.sources WHERE lower(name)=lower($1) "
                "AND lifecycle<>'deleted')",
                definition.name,
            ):
                raise SourceConflict("source_name_taken")
            source = uuid4()
            await tx.execute(
                """INSERT INTO df.sources(id,tenant_id,key,name,type,description,config,
                    allow_actions,
                    max_concurrency,owner_id,created_by,credential_version)
                   VALUES($1,$2,$3,$4,$5,$6,$7::jsonb,$8,$9,$10,$10,$11)""",
                source,
                principal.tenant_id,
                definition.key,
                definition.name,
                definition.kind,
                definition.description,
                json.dumps(definition.config),
                definition.allow_actions,
                definition.max_concurrency,
                principal.user_id,
                1 if slots else 0,
            )
            if slots:
                await _write(
                    tx,
                    principal.tenant_id,
                    source,
                    1,
                    await _seal_slots_for_write(
                        tx, self.settings, principal.tenant_id, source, 1, slots
                    ),
                )
            await self._sources._audit(
                tx, principal, source, "source.create", key=definition.key, type=definition.kind
            )
            return await self._sources._view(tx, principal, source)

    async def disable_http(
        self, principal: Principal, source: UUID, impact_digest: str
    ) -> SourceView:
        """Reversible HTTP-only pause after explicit current impact confirmation."""
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._sources._permission(tx, principal, source, manage=True)
            row = await _row(tx, source, locked=True)
            if row["type"] != "http_api" or row["lifecycle"] != "enabled":
                raise SourceConflict("source_state_invalid")
            impact = await _impact(tx, source)
            if impact.digest != impact_digest:
                raise SourceConflict("impact_changed")
            if await tx.fetchval(
                """SELECT EXISTS(SELECT 1 FROM df.actions WHERE source_id=$1
                    UNION ALL SELECT 1 FROM df.df_jobs WHERE target_id=$1
                    AND status IN ('pending','running'))""",
                source,
            ):
                raise SourceConflict("source_in_use")
            await tx.execute(
                "UPDATE df.sources SET lifecycle='disabled',updated_at=clock_timestamp() "
                "WHERE id=$1",
                source,
            )
            await self._sources._audit(
                tx, principal, source, "source.disable", impact_digest=impact.digest
            )
            return await self._sources._view(tx, principal, source)

    async def update_http_config(
        self, principal: Principal, source: UUID, expected_version: int, config: dict[str, Any]
    ) -> SourceView:
        """Disabled/draft HTTP declarations only. Existing credentials never rebound."""
        validate_spec(config)
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._sources._permission(tx, principal, source, manage=True)
            row = await _row(tx, source)
            if row["type"] != "http_api" or row["lifecycle"] not in ("draft", "disabled"):
                raise SourceConflict("source_state_invalid")
            if row["config_version"] != expected_version:
                raise SourceConflict("source_version_conflict")
            current = json.loads(row["config"])
            if (
                _expected_slots(current) != _expected_slots(config)
                or current["auth"] != config["auth"]
            ):
                raise SourceConflict("credential_missing")
            policy = await self._policy(tx)
            fingerprint = _fingerprint(row)
        addresses = [config["base_url"]]
        if config["auth"]["type"] == "oauth2_client_credentials":
            addresses.append(config["auth"]["token_url"])
        for address in addresses:
            _, host, port = origin(checked_url(address))
            try:
                await pin_target(policy, host, port)
            except EgressDenied as exc:
                if exc.category != "dns_failed":
                    raise
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._sources._permission(tx, principal, source, manage=True)
            found = await _row(tx, source, locked=True)
            if _fingerprint(found) != fingerprint or found["lifecycle"] != row["lifecycle"]:
                raise SourceConflict("source_version_conflict")
            if await self._policy(tx) != policy:
                raise SourceConflict("source_version_conflict")
            if current != config:
                await tx.execute(
                    """UPDATE df.sources SET config=$2::jsonb,config_version=config_version+1,
                       discovery_status=CASE WHEN discovery_status='succeeded' THEN 'stale'
                         ELSE discovery_status END,updated_at=clock_timestamp() WHERE id=$1""",
                    source,
                    json.dumps(config),
                )
                await self._sources._audit(
                    tx, principal, source, "source.update", config_changed=True
                )
            return await self._sources._view(tx, principal, source)

    async def replace_http_slots(
        self, principal: Principal, source: UUID, expected_version: int, slots: dict[str, Secret]
    ) -> SourceView:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._sources._permission(tx, principal, source, manage=True)
            row = await _row(tx, source, locked=True)
            if (
                row["type"] != "http_api"
                or row["lifecycle"] not in ("draft", "disabled")
                or row["config_version"] != expected_version
            ):
                raise SourceConflict("source_state_invalid")
            if frozenset(slots) != _expected_slots(json.loads(row["config"])):
                raise SourceConflict("credential_missing")
            version = int(row["credential_version"]) + 1
            if slots:
                await _write(
                    tx,
                    principal.tenant_id,
                    source,
                    version,
                    await _seal_slots_for_write(
                        tx, self.settings, principal.tenant_id, source, version, slots
                    ),
                )
            else:
                await tx.execute(
                    "DELETE FROM df.sealed_secrets WHERE owner_id=$1 "
                    "AND owner_kind='source_credential'",
                    source,
                )
            await tx.execute(
                """UPDATE df.sources SET config_version=config_version+1,credential_version=$2,
                    discovery_status=CASE WHEN discovery_status='succeeded' THEN 'stale'
                    ELSE discovery_status END,
                    updated_at=clock_timestamp() WHERE id=$1""",
                source,
                version,
            )
            await self._sources._audit(
                tx, principal, source, "source.update", credential_changed=True
            )
            return await self._sources._view(tx, principal, source)

    async def test_http(
        self, principal: Principal, source: UUID, params: dict[str, Any] | None = None
    ) -> ProbeResult:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._sources._permission(tx, principal, source, manage=True)
            row = await _row(tx, source, locked=True)
            if row["type"] != "http_api":
                raise SourceConflict("source_type_unsupported")
            config = json.loads(row["config"])
            endpoint = config.get("test_endpoint")
            selected = next(
                (ep for ep in config.get("read_endpoints", []) if ep["key"] == endpoint), None
            )
            if selected is None or (selected["method"] != "GET" and not selected.get("safe")):
                raise SourceConflict("source_test_failed")
            epoch = await http_credential_epoch(
                tx, self.settings.master_key, self.settings.master_key_previous, config
            )
            slots = await _load_slots(
                tx,
                principal.tenant_id,
                source,
                row["credential_version"],
                self.settings.master_key,
                config,
                previous=self.settings.master_key_previous,
            )
            if (
                await http_credential_epoch(
                    tx, self.settings.master_key, self.settings.master_key_previous, config
                )
                != epoch
            ):
                raise SourceConflict("source_version_conflict")
            policy = await self._policy(tx)
            fingerprint = _fingerprint(row)
            attempts = await tx.fetchval(
                """SELECT count(*) FROM df.audit_log WHERE action='source.test.request'
                    AND target_id=$1 AND occurred_at>clock_timestamp()-interval '60 seconds'""",
                str(source),
            )
            if attempts >= 6:
                raise SourceConflict("too_many_requests")
            await self._sources._audit(tx, principal, source, "source.test.request")
        for item in config.get("read_endpoints", []):
            if item["key"] == endpoint:
                item["max_pages"] = 1

        async def authorize() -> None:
            # Revalidate after Reader rate/slot/DNS waits and before each
            # network hop, including OAuth refresh/retry; no held meta txn.
            if epoch is None:
                return
            try:
                async with self.db.in_tenant(principal.tenant_id) as scoped:
                    await self._sources._permission(scoped, principal, source, manage=True)
                    current = await _row(scoped, source)
                    if _fingerprint(current) != fingerprint or await self._policy(scoped) != policy:
                        raise SourceConflict("source_version_conflict")
                    if (
                        await http_credential_epoch(
                            scoped,
                            self.settings.master_key,
                            self.settings.master_key_previous,
                            config,
                        )
                        != epoch
                    ):
                        raise SourceConflict("source_version_conflict")
                    fresh = await _load_slots(
                        scoped,
                        principal.tenant_id,
                        source,
                        row["credential_version"],
                        self.settings.master_key,
                        config,
                        previous=self.settings.master_key_previous,
                    )
                    if fresh != slots:
                        raise SourceConflict("credential_missing")
            except (SourceConflict, PolicyError):
                raise HttpFailure("permission_denied") from None

        start = self.clock.now()
        try:
            reader = Reader(
                config, slots, policy, concurrency=row["max_concurrency"], clock=self.clock
            )
            async with asyncio.timeout(20):
                await reader.read(
                    endpoint, params or {}, realtime=False, max_rows=1, authorize=authorize
                )
            category = "ok"
        except TimeoutError:
            category = "timeout"
        except HttpFailure as exc:
            recognized = {
                "dns_failed",
                "egress_blocked",
                "auth_failed",
                "database_not_found",
                "permission_denied",
                "protocol_error",
                "upstream_error",
                "timeout",
            }
            category = (
                exc.category
                if exc.category in recognized
                else ("connect_refused" if exc.category == "connect_failed" else "protocol_error")
            )
        end = self.clock.now()
        report = ProbeResult(
            category == "ok",
            category,
            (),
            "",
            max(0, int((end - start).total_seconds() * 1000)),
            end,
        )
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._sources._permission(tx, principal, source, manage=True)
            current = await _row(tx, source, locked=True)
            if (
                _fingerprint(current) != fingerprint
                or await http_credential_epoch(
                    tx, self.settings.master_key, self.settings.master_key_previous, config
                )
                != epoch
                or not await repository.record_probe(
                    tx, principal.tenant_id, source, row["config_version"], report
                )
            ):
                raise SourceConflict("source_state_invalid")
            await self._sources._audit(tx, principal, source, "source.test", category=category)
        return report

    async def enable(self, principal: Principal, source: UUID) -> SourceView:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._sources._permission(tx, principal, source, manage=True)
            version = await require_verified_for_enable(tx, principal.tenant_id, source)
            row = await _row(tx, source)
            if row["type"] == "file":
                if not await tx.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM df.file_versions WHERE source_id=$1 "
                    "AND status='ready')",
                    source,
                ):
                    raise SourceConflict("source_not_verified")
            elif row["type"] == "http_api":
                config = json.loads(row["config"])
                await _load_slots(
                    tx,
                    principal.tenant_id,
                    source,
                    row["credential_version"],
                    self.settings.master_key,
                    config,
                    previous=self.settings.master_key_previous,
                )
                await register_endpoints(
                    tx, principal.tenant_id, source, principal.user_id, row, config
                )
            else:
                raise SourceConflict("source_type_unsupported")
            await tx.execute(
                "UPDATE df.sources SET lifecycle='enabled',updated_at=clock_timestamp() "
                "WHERE id=$1",
                source,
            )
            await self._sources._audit(
                tx, principal, source, "source.enable", config_version=version
            )
            return await self._sources._view(tx, principal, source)
