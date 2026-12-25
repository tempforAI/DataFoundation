"""Internal source service, not an HTTP route.

The trusted policy adapter authorizes in the same tenant transaction. Native I/O
takes place outside metadb transactions and outcomes are committed only if the
exact candidate configuration still matches. No credentials in public responses.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from datafoundation.audit.oplog import Actor, record
from datafoundation.config import Secret
from datafoundation.jobs.queue import enqueue
from datafoundation.policy.decision import PolicyError, decide_resource
from datafoundation.policy.repository import Snapshot, load_snapshot_tx
from datafoundation.store import Database, Tx
from datafoundation.store.db import Row
from datafoundation.store.sealing import DecryptError
from datafoundation.tenancy.principal import Principal

from .credentials import CredentialEpoch, read_credential_epoch
from .discovery_enqueue import DiscoveryTicket, schedule_discovery
from .egress import EgressDenied, EgressPolicy, pin_target
from .postgres import ProbeResult, probe_postgres
from .repository import (
    SourceConflict,
    create_database_source,
    credential_status,
    load_password,
    record_probe,
    replace_password,
    require_verified_for_enable,
)
from .source import DatabaseSource, PostgresConfig, parse_database_config
from .source_slots import SOURCE_SLOTS, SourceBusy, SourceCloseUnconfirmed


@dataclass(frozen=True)
class SourceView:
    id: UUID
    key: str
    name: str
    kind: str
    lifecycle: str
    config_version: int
    credential_set: bool
    needs_retest: bool


@dataclass(frozen=True)
class Impact:
    count: int
    digest: str


def _hash(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _fingerprint(row: Row) -> str:
    return _hash(
        [
            str(row["id"]),
            row["type"],
            json.loads(row["config"]),
            row["allow_actions"],
            row["config_version"],
            row["credential_version"],
        ]
    )


async def _row(tx: Tx, source: UUID, *, locked: bool = False) -> Row:
    sql = """SELECT id,key,name,type,description,config::text,allow_actions,max_concurrency,
        query_timeout_seconds,config_version,credential_version,lifecycle,connectivity_status,
        connectivity_config_version,discovery_status,updated_at FROM df.sources
        WHERE id=$1 AND lifecycle<>'deleted'"""
    row = await tx.fetchrow(sql + (" FOR UPDATE" if locked else ""), source)
    if row is None:
        raise SourceConflict("source_not_found")
    return row


async def _active(tx: Tx, principal: Principal) -> None:
    if principal.tenant_suspended or not await tx.fetchval(
        """SELECT EXISTS(SELECT 1 FROM df.tenants t JOIN df.org_members m
        ON m.tenant_id=t.id JOIN df.web_sessions s ON s.tenant_id=t.id AND s.user_id=m.id
        WHERE t.id=$1 AND t.status='active' AND m.id=$2 AND m.status='active' AND s.id=$3
        AND s.ended_at IS NULL AND s.idle_expires_at>clock_timestamp()
        AND s.absolute_expires_at>clock_timestamp())""",
        principal.tenant_id,
        principal.user_id,
        principal.session_id,
    ):
        raise SourceConflict("permission_denied")


async def _feature(tx: Tx, principal: Principal) -> None:
    # Tenant row lock matches policy and organization version writers.
    await tx.fetchval("SELECT id FROM df.tenants WHERE id=$1 FOR UPDATE", principal.tenant_id)
    allowed = await tx.fetchval(
        """SELECT EXISTS(SELECT 1 FROM df.org_members m WHERE m.id=$1 AND m.status='active'
        AND (m.identity='owner' OR EXISTS(
           SELECT 1 FROM df.feature_grants f WHERE 'df.source.manage'=ANY(f.features)
           AND (f.role_key=m.identity OR f.role_key IN
              (SELECT role_key FROM df.org_member_roles WHERE user_id=m.id)))))""",
        principal.user_id,
    )
    if principal.tenant_suspended or not principal.has("df.source.manage") or not allowed:
        raise SourceConflict("permission_denied")


async def _policy_snapshot(tx: Tx, principal: Principal) -> Snapshot:
    try:
        return await load_snapshot_tx(tx, principal.tenant_id, principal.user_id, "web")
    except PolicyError:
        raise SourceConflict("permission_denied") from None


class SourceService:
    def __init__(
        self,
        db: Database,
        master: Secret,
        policy: EgressPolicy,
        *,
        previous: Secret | None = None,
    ) -> None:
        self.db, self.master, self.policy = db, master, policy
        self.previous = previous

    async def _epoch(self, tx: Tx, *, for_write: bool = False) -> CredentialEpoch:
        try:
            return await read_credential_epoch(tx, self.master, self.previous, for_write=for_write)
        except DecryptError:
            raise SourceConflict("credential_missing") from None

    async def _permission(
        self, tx: Tx, principal: Principal, source: UUID, *, manage: bool
    ) -> None:
        await _active(tx, principal)
        if manage:
            await _feature(tx, principal)
        snap = await _policy_snapshot(tx, principal)
        now = await tx.fetchval("SELECT clock_timestamp()")
        if not decide_resource(snap.principal, "source", str(source), "discover", snap.grants, now):
            raise SourceConflict("source_not_found")
        await _row(tx, source)
        if manage and not decide_resource(
            snap.principal, "source", str(source), "manage", snap.grants, now
        ):
            raise SourceConflict("permission_denied")

    async def _audit(
        self, tx: Tx, principal: Principal, source: UUID, action: str, **detail: object
    ) -> None:
        await record(
            tx,
            tenant_id=principal.tenant_id,
            actor=Actor("member", str(principal.user_id), principal.name),
            action=action,
            target_type="source",
            target_id=str(source),
            detail=detail,
        )

    async def _view(self, tx: Tx, principal: Principal, source: UUID) -> SourceView:
        row = await _row(tx, source)
        cred = await credential_status(tx, principal.tenant_id, source)
        return SourceView(
            source,
            row["key"],
            row["name"],
            row["type"],
            row["lifecycle"],
            row["config_version"],
            cred.set,
            row["connectivity_config_version"] != row["config_version"],
        )

    async def get(self, principal: Principal, source: UUID) -> SourceView:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._permission(tx, principal, source, manage=False)
            return await self._view(tx, principal, source)

    async def create(
        self,
        principal: Principal,
        spec: DatabaseSource,
        password: Secret,
    ) -> SourceView:
        # Check current session/tenant before doing DNS; then recheck on commit.
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await _active(tx, principal)
            await _feature(tx, principal)
            await _policy_snapshot(tx, principal)
        try:
            await pin_target(self.policy, spec.config.host, spec.config.port)
        except EgressDenied as exc:
            if exc.category != "dns_failed":
                raise
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await _active(tx, principal)
            await _feature(tx, principal)
            await _policy_snapshot(tx, principal)
            await tx.fetchval(
                "SELECT id FROM df.tenants WHERE id=$1 FOR UPDATE", principal.tenant_id
            )
            if (
                await tx.fetchval("SELECT count(*) FROM df.sources WHERE lifecycle<>'deleted'")
            ) >= 50:
                raise SourceConflict("permission_denied")
            if await tx.fetchval("SELECT EXISTS(SELECT 1 FROM df.sources WHERE key=$1)", spec.key):
                raise SourceConflict("source_key_taken")
            if await tx.fetchval(
                "SELECT EXISTS(SELECT 1 FROM df.sources WHERE lower(name)=lower($1) "
                "AND lifecycle<>'deleted')",
                spec.name,
            ):
                raise SourceConflict("source_name_taken")
            source = await create_database_source(
                tx,
                principal.tenant_id,
                principal.user_id,
                spec,
                self.master,
                password,
                previous=self.previous,
            )
            await self._audit(tx, principal, source, "source.create", key=spec.key, type=spec.kind)
            return await self._view(tx, principal, source)

    async def _probe_registered(
        self,
        principal: Principal,
        source: UUID,
        expected: Row,
        config: PostgresConfig,
        password: Secret | None,
        *,
        allow_actions: bool,
        candidate: bool = False,
    ) -> tuple[ProbeResult, CredentialEpoch]:
        try:
            async with SOURCE_SLOTS.hold(principal.tenant_id, source, expected["max_concurrency"]):
                # The bounded wait does not keep a metadata transaction or
                # authorize a newer credential, capacity, config or session.
                async with self.db.in_tenant(principal.tenant_id) as tx:
                    await self._permission(tx, principal, source, manage=True)
                    current = await _row(tx, source)
                    if current != expected:
                        raise SourceConflict("source_version_conflict")
                    epoch = await self._epoch(tx, for_write=candidate)
                    if not candidate:
                        password = await load_password(
                            tx,
                            principal.tenant_id,
                            source,
                            current["credential_version"],
                            self.master,
                            previous=self.previous,
                        )
                        if await self._epoch(tx) != epoch:
                            raise SourceConflict("source_version_conflict")
                    if password is None:
                        raise SourceConflict("credential_missing")
                outcome = await probe_postgres(
                    config, password, self.policy, allow_actions=allow_actions
                )
                return outcome, epoch
        except DecryptError:
            raise SourceConflict("credential_missing") from None
        except SourceBusy:
            raise SourceConflict("source_busy") from None
        except SourceCloseUnconfirmed:
            raise SourceConflict("source_unreachable") from None

    async def test(self, principal: Principal, source: UUID) -> ProbeResult:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._permission(tx, principal, source, manage=True)
            row = await _row(tx, source)
            if row["type"] != "postgresql":
                raise SourceConflict("source_type_unsupported")
            config = parse_database_config(
                "postgresql", self.policy.mode, json.loads(row["config"])
            )
            if not isinstance(config, PostgresConfig):
                raise SourceConflict("source_type_unsupported")
            fingerprint = _fingerprint(row)
        outcome, epoch = await self._probe_registered(
            principal, source, row, config, None, allow_actions=row["allow_actions"]
        )
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._permission(tx, principal, source, manage=True)
            current = await _row(tx, source, locked=True)
            if (
                _fingerprint(current) != fingerprint
                or await self._epoch(tx) != epoch
                or not await record_probe(
                    tx, principal.tenant_id, source, row["config_version"], outcome
                )
            ):
                raise SourceConflict("source_version_conflict")
            await self._audit(tx, principal, source, "source.test", category=outcome.category)
        return outcome

    async def replace_credential(
        self, principal: Principal, source: UUID, expected_version: int, password: Secret | None
    ) -> SourceView:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._permission(tx, principal, source, manage=True)
            row = await _row(tx, source)
            if row["config_version"] != expected_version:
                raise SourceConflict("source_version_conflict")
            fingerprint = _fingerprint(row)
            config = None
            if row["lifecycle"] == "enabled":
                if password is None or row["type"] != "postgresql":
                    raise SourceConflict("source_test_failed")
                config = parse_database_config(
                    "postgresql", self.policy.mode, json.loads(row["config"])
                )
        outcome = None
        epoch = None
        if config is not None:
            if not isinstance(config, PostgresConfig) or password is None:
                raise SourceConflict("source_test_failed")
            outcome, epoch = await self._probe_registered(
                principal,
                source,
                row,
                config,
                password,
                allow_actions=row["allow_actions"],
                candidate=True,
            )
            if not outcome.ok:
                raise SourceConflict("source_test_failed")
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._permission(tx, principal, source, manage=True)
            current = await _row(tx, source, locked=True)
            if (
                _fingerprint(current) != fingerprint
                or current["lifecycle"] != row["lifecycle"]
                or (epoch is not None and await self._epoch(tx, for_write=True) != epoch)
            ):
                raise SourceConflict("source_version_conflict")
            version = await replace_password(
                tx,
                principal.tenant_id,
                source,
                expected_version,
                self.master,
                password,
                verified=outcome,
                previous=self.previous,
            )
            await self._audit(
                tx,
                principal,
                source,
                "source.update",
                config_version=version,
                credential_changed=True,
            )
            return await self._view(tx, principal, source)

    async def discover(
        self,
        principal: Principal,
        source: UUID,
        *,
        request_id: UUID | None = None,
    ) -> DiscoveryTicket:
        """Manual discovery of the current verified database source generation."""
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._permission(tx, principal, source, manage=True)
            row = await _row(tx, source, locked=True)
            if row["type"] != "postgresql":
                raise SourceConflict("source_type_unsupported")
            version = row["config_version"]
            if row["connectivity_status"] != "ok" or row["connectivity_config_version"] != version:
                raise SourceConflict("source_not_verified")
            if not (await credential_status(tx, principal.tenant_id, source)).set:
                raise SourceConflict("credential_missing")
            ticket = await schedule_discovery(
                tx, principal.tenant_id, source, version, principal.user_id
            )
            await record(
                tx,
                tenant_id=principal.tenant_id,
                actor=Actor("member", str(principal.user_id), principal.name),
                action="source.discover",
                target_type="source",
                target_id=str(source),
                detail={
                    "job_id": str(ticket.job_id),
                    "discovery_id": str(ticket.discovery_id),
                    "config_version": version,
                },
                request_id=request_id,
            )
            return ticket

    async def enable(self, principal: Principal, source: UUID) -> SourceView:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._permission(tx, principal, source, manage=True)
            version = await require_verified_for_enable(tx, principal.tenant_id, source)
            row = await _row(tx, source)
            if not (await credential_status(tx, principal.tenant_id, source)).set:
                raise SourceConflict("credential_missing")
            await tx.execute(
                "UPDATE df.sources SET lifecycle='enabled',updated_at=clock_timestamp() "
                "WHERE id=$1",
                source,
            )
            if row["discovery_status"] == "never":
                discovery = await tx.fetchval(
                    """INSERT INTO df.source_discoveries(tenant_id,source_id,seq,config_version)
                    VALUES($1,$2,1,$3) RETURNING id""",
                    principal.tenant_id,
                    source,
                    version,
                )
                job = await enqueue(
                    tx,
                    tenant_id=principal.tenant_id,
                    kind="source_discovery",
                    target_id=source,
                    idempotency_key=f"source-discovery:{discovery}",
                    dedupe_key=f"source-discovery:{source}",
                    payload={"discovery_id": str(discovery), "config_version": version},
                    requested_by=principal.user_id,
                )
                if job is None:
                    raise SourceConflict("discovery_in_progress")
                await tx.execute(
                    "UPDATE df.source_discoveries SET job_id=$2 WHERE id=$1", discovery, job
                )
                await tx.execute(
                    "UPDATE df.sources SET discovery_status='running' WHERE id=$1", source
                )
            await self._audit(tx, principal, source, "source.enable", config_version=version)
            return await self._view(tx, principal, source)

    async def update(
        self,
        principal: Principal,
        source: UUID,
        expected_version: int,
        spec: DatabaseSource,
        *,
        expected_updated_at: datetime | None = None,
    ) -> SourceView:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._permission(tx, principal, source, manage=True)
            row = await _row(tx, source)
            if (
                row["config_version"] != expected_version
                or (expected_updated_at is not None and row["updated_at"] != expected_updated_at)
                or row["key"] != spec.key
                or row["type"] != spec.kind
            ):
                raise SourceConflict("source_version_conflict")
            changed = (
                json.loads(row["config"]) != spec.config.model_dump(mode="json")
                or row["allow_actions"] != spec.allow_actions
            )
            fingerprint = _fingerprint(row)
            previous_updated = row["updated_at"]
            needs_probe = changed and row["lifecycle"] == "enabled"
            if needs_probe and not isinstance(spec.config, PostgresConfig):
                raise SourceConflict("source_type_unsupported")
        outcome = None
        epoch = None
        if changed:
            try:
                await pin_target(self.policy, spec.config.host, spec.config.port)
            except EgressDenied as exc:
                if exc.category != "dns_failed":
                    raise
            if needs_probe:
                if not isinstance(spec.config, PostgresConfig):
                    raise SourceConflict("source_type_unsupported")
                outcome, epoch = await self._probe_registered(
                    principal, source, row, spec.config, None, allow_actions=spec.allow_actions
                )
                if not outcome.ok:
                    raise SourceConflict("source_test_failed")
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._permission(tx, principal, source, manage=True)
            current = await _row(tx, source, locked=True)
            if (
                _fingerprint(current) != fingerprint
                or current["updated_at"] != previous_updated
                or current["lifecycle"] != row["lifecycle"]
                or (epoch is not None and await self._epoch(tx) != epoch)
            ):
                raise SourceConflict("source_version_conflict")
            if await tx.fetchval(
                "SELECT EXISTS(SELECT 1 FROM df.sources WHERE lower(name)=lower($1) "
                "AND lifecycle<>'deleted' AND id<>$2)",
                spec.name,
                source,
            ):
                raise SourceConflict("source_name_taken")
            version = expected_version + int(changed)
            await tx.execute(
                """UPDATE df.sources SET name=$2,description=$3,config=$4::jsonb,allow_actions=$5,
                max_concurrency=$6,query_timeout_seconds=$7,config_version=$8,updated_at=clock_timestamp(),
                discovery_status=CASE WHEN $9 AND discovery_status='succeeded' THEN 'stale'
                ELSE discovery_status END WHERE id=$1""",
                source,
                spec.name,
                spec.description,
                spec.config.model_dump_json(),
                spec.allow_actions,
                spec.max_concurrency,
                spec.query_timeout_seconds,
                version,
                changed,
            )
            if outcome is not None and not await record_probe(
                tx, principal.tenant_id, source, version, outcome
            ):
                raise SourceConflict("source_version_conflict")
            await self._audit(tx, principal, source, "source.update", config_version=version)
            return await self._view(tx, principal, source)

    async def impact(self, principal: Principal, source: UUID) -> Impact:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._permission(tx, principal, source, manage=True)
            await _row(tx, source)
            return await _impact(tx, source)

    async def disable(self, principal: Principal, source: UUID, impact_digest: str) -> SourceView:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._permission(tx, principal, source, manage=True)
            row = await _row(tx, source, locked=True)
            if row["lifecycle"] not in ("enabled", "draft"):
                raise SourceConflict("source_state_invalid")
            impact = await _impact(tx, source)
            if impact.digest != impact_digest:
                raise SourceConflict("impact_changed")
            if impact.count:
                raise SourceConflict("source_in_use")
            await tx.execute(
                "UPDATE df.sources SET lifecycle='disabled',updated_at=clock_timestamp() "
                "WHERE id=$1",
                source,
            )
            await self._audit(tx, principal, source, "source.disable", impact_digest=impact.digest)
            return await self._view(tx, principal, source)

    async def delete(self, principal: Principal, source: UUID, impact_digest: str) -> None:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._permission(tx, principal, source, manage=True)
            row = await _row(tx, source, locked=True)
            if row["lifecycle"] != "disabled":
                raise SourceConflict("source_not_disabled")
            impact = await _impact(tx, source)
            if impact.digest != impact_digest:
                raise SourceConflict("impact_changed")
            if impact.count:
                raise SourceConflict("source_in_use")
            await replace_password(
                tx,
                principal.tenant_id,
                source,
                row["config_version"],
                self.master,
                None,
                previous=self.previous,
            )
            await tx.execute(
                """UPDATE df.sources SET lifecycle='deleted',deleted_at=clock_timestamp(),
                updated_at=clock_timestamp() WHERE id=$1""",
                source,
            )
            await self._audit(tx, principal, source, "source.delete", impact_digest=impact.digest)


async def source_generation(tx: Tx) -> str:
    """Source component of §08 generation; lake configuration hashed separately."""
    rows = await tx.fetch(
        "SELECT id,config_version FROM df.sources WHERE lifecycle='enabled' ORDER BY id"
    )
    return _hash([[str(row["id"]), row["config_version"]] for row in rows])


async def _impact(tx: Tx, source: UUID) -> Impact:
    # Conservative first slice: any dependency blocks destructive operations.
    # Broader dependency traversal/cascade is owned by the lineage packages.
    refs = await tx.fetch(
        """SELECT 'dataset' AS kind,id FROM df.datasets WHERE source_id=$1
        UNION ALL SELECT 'action',id FROM df.actions WHERE source_id=$1
        UNION ALL SELECT 'file_version',id FROM df.file_versions WHERE source_id=$1
        UNION ALL SELECT 'discovery',id FROM df.source_discoveries WHERE source_id=$1
          AND status='running'
        UNION ALL SELECT 'job',id FROM df.df_jobs WHERE target_id=$1
          AND status IN ('pending','running')
        ORDER BY kind,id""",
        source,
    )
    values = [[row["kind"], str(row["id"])] for row in refs]
    return Impact(len(values), _hash(values)[:16])
