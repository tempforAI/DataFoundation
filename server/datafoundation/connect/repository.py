"""Internal tenant-scoped source credential repository.

Callers supply a tenant transaction; database RLS is an additional boundary.
No external I/O or credential material is returned in public metadata.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from datafoundation.config import Secret
from datafoundation.store.db import Tx
from datafoundation.store.sealing import DecryptError, Sealed

from .credentials import credential_ring, seal_password, unseal_password
from .postgres import ProbeResult
from .source import DatabaseSource


class SourceConflict(ValueError):
    """Safe source/version/lifecycle conflict."""


@dataclass(frozen=True)
class CredentialStatus:
    set: bool
    updated_at: datetime | None
    version: int


async def _write(tx: Tx, tenant: UUID, source: UUID, version: int, sealed: Sealed) -> None:
    await tx.execute(
        """INSERT INTO df.sealed_secrets
        (tenant_id, owner_kind, owner_id, version, kek_id, wrapped_dek,
         dek_nonce, nonce, ciphertext)
        VALUES ($1,'source_credential',$2,$3,$4,$5,$6,$7,$8)
        ON CONFLICT (tenant_id, owner_kind, owner_id) DO UPDATE SET
        version=EXCLUDED.version,kek_id=EXCLUDED.kek_id,wrapped_dek=EXCLUDED.wrapped_dek,
        dek_nonce=EXCLUDED.dek_nonce,nonce=EXCLUDED.nonce,ciphertext=EXCLUDED.ciphertext,
        updated_at=clock_timestamp()""",
        tenant,
        source,
        version,
        sealed.kek_id,
        sealed.wrapped_dek,
        sealed.dek_nonce,
        sealed.nonce,
        sealed.ciphertext,
    )


async def create_database_source(
    tx: Tx,
    tenant: UUID,
    owner: UUID,
    spec: DatabaseSource,
    master: Secret,
    password: Secret | None,
    *,
    previous: Secret | None = None,
) -> UUID:
    source = uuid4()
    sealed = None
    if password is not None:
        try:
            ring = await credential_ring(tx, master, previous, for_write=True)
            sealed = seal_password(ring, tenant, source, 1, password)
        except DecryptError:
            raise SourceConflict("credential_missing") from None
    await tx.execute(
        """INSERT INTO df.sources
        (id,tenant_id,key,name,type,description,config,allow_actions,max_concurrency,
         query_timeout_seconds,owner_id,created_by,credential_version)
        VALUES ($1,$2,$3,$4,$5,$6,$7::jsonb,$8,$9,$10,$11,$11,$12)""",
        source,
        tenant,
        spec.key,
        spec.name,
        spec.kind,
        spec.description,
        spec.config.model_dump_json(),
        spec.allow_actions,
        spec.max_concurrency,
        spec.query_timeout_seconds,
        owner,
        1 if sealed is not None else 0,
    )
    if sealed is not None:
        await _write(tx, tenant, source, 1, sealed)
    return source


async def replace_password(
    tx: Tx,
    tenant: UUID,
    source: UUID,
    expected_config_version: int,
    master: Secret,
    password: Secret | None,
    *,
    verified: ProbeResult | None = None,
    previous: Secret | None = None,
) -> int:
    row = await tx.fetchrow(
        """SELECT config_version,credential_version,lifecycle FROM df.sources
        WHERE tenant_id=$1 AND id=$2 FOR UPDATE""",
        tenant,
        source,
    )
    if (
        row is None
        or row["config_version"] != expected_config_version
        or row["lifecycle"] not in ("draft", "disabled", "enabled")
        or (
            row["lifecycle"] == "enabled"
            and (
                password is None or verified is None or not verified.ok or verified.category != "ok"
            )
        )
    ):
        raise SourceConflict("source_version_or_lifecycle_conflict")
    version = int(row["credential_version"]) + 1
    if password is None:
        await tx.execute(
            """DELETE FROM df.sealed_secrets WHERE tenant_id=$1 AND owner_id=$2
            AND owner_kind='source_credential'""",
            tenant,
            source,
        )
    else:
        try:
            ring = await credential_ring(tx, master, previous, for_write=True)
            value = seal_password(ring, tenant, source, version, password)
        except DecryptError:
            raise SourceConflict("credential_missing") from None
        await _write(tx, tenant, source, version, value)
    await tx.execute(
        """UPDATE df.sources SET credential_version=$3,config_version=config_version+1,
        discovery_status=CASE WHEN discovery_status='succeeded'
        THEN 'stale' ELSE discovery_status END,updated_at=clock_timestamp()
        WHERE tenant_id=$1 AND id=$2""",
        tenant,
        source,
        version,
    )
    if verified is not None and not await record_probe(
        tx, tenant, source, expected_config_version + 1, verified
    ):
        raise SourceConflict("source_version_conflict")
    return expected_config_version + 1


async def credential_status(tx: Tx, tenant: UUID, source: UUID) -> CredentialStatus:
    row = await tx.fetchrow(
        """SELECT s.credential_version, c.updated_at FROM df.sources s
        LEFT JOIN df.sealed_secrets c ON c.tenant_id=s.tenant_id AND c.owner_id=s.id
        AND c.owner_kind='source_credential' AND c.version=s.credential_version
        WHERE s.tenant_id=$1 AND s.id=$2 AND s.lifecycle<>'deleted'""",
        tenant,
        source,
    )
    if row is None:
        raise SourceConflict("source_not_found")
    return CredentialStatus(
        row["updated_at"] is not None, row["updated_at"], row["credential_version"]
    )


async def load_password(
    tx: Tx,
    tenant: UUID,
    source: UUID,
    expected_credential_version: int,
    master: Secret,
    *,
    previous: Secret | None = None,
) -> Secret:
    row = await tx.fetchrow(
        """SELECT c.kek_id,c.wrapped_dek,c.dek_nonce,c.nonce,c.ciphertext
        FROM df.sources s JOIN df.sealed_secrets c
        ON c.tenant_id=s.tenant_id AND c.owner_id=s.id
        AND c.owner_kind='source_credential' AND c.version=s.credential_version
        WHERE s.tenant_id=$1 AND s.id=$2 AND s.credential_version=$3
        AND s.lifecycle<>'deleted'""",
        tenant,
        source,
        expected_credential_version,
    )
    if row is None:
        raise SourceConflict("credential_missing")
    sealed = Sealed(
        row["kek_id"], row["wrapped_dek"], row["dek_nonce"], row["nonce"], row["ciphertext"]
    )
    ring = await credential_ring(tx, master, previous)
    return unseal_password(ring, tenant, source, expected_credential_version, sealed)


_PROBE_CATEGORIES = frozenset(
    {
        "ok",
        "dns_failed",
        "egress_blocked",
        "connect_timeout",
        "connect_refused",
        "tls_failed",
        "auth_failed",
        "database_not_found",
        "permission_denied",
        "protocol_error",
        "upstream_error",
        "timeout",
        "unknown",
    }
)


async def record_probe(
    tx: Tx,
    tenant: UUID,
    source: UUID,
    expected_config_version: int,
    result: ProbeResult,
) -> bool:
    """Only server-produced ProbeResult; stale completions never overwrite current state.

    External I/O is completed before opening this transaction. The caller must
    append source.test audit in the same transaction and enforce test throttling.
    """
    if (
        result.category not in _PROBE_CATEGORIES
        or result.ok != (result.category == "ok")
        or result.checked_at.tzinfo is None
        or result.latency_ms < 0
    ):
        raise ValueError("invalid probe result")
    applied = await tx.fetchval(
        """UPDATE df.sources SET connectivity_status=$4, connectivity_category=$5,
        connectivity_checked_at=$6, connectivity_config_version=$3,
        updated_at=clock_timestamp()
        WHERE tenant_id=$1 AND id=$2 AND config_version=$3 AND lifecycle<>'deleted'
        AND (connectivity_config_version IS DISTINCT FROM $3 OR connectivity_checked_at IS NULL
             OR connectivity_checked_at < $6)
        RETURNING true""",
        tenant,
        source,
        expected_config_version,
        "ok" if result.ok else "failed",
        result.category,
        result.checked_at,
    )
    return applied is True


async def require_verified_for_enable(
    tx: Tx,
    tenant: UUID,
    source: UUID,
) -> int:
    """Lock and check the enable preconditions; do not enable without orchestration.

    The caller must hold the transaction while applying lifecycle, engine generation,
    discovery scheduling and audit changes. No side effects are performed here.
    """
    row = await tx.fetchrow(
        """SELECT lifecycle,config_version,connectivity_config_version,connectivity_status
        FROM df.sources WHERE tenant_id=$1 AND id=$2 FOR UPDATE""",
        tenant,
        source,
    )
    if row is None or row["lifecycle"] not in ("draft", "disabled"):
        raise SourceConflict("source_state_invalid")
    if (
        row["connectivity_status"] != "ok"
        or row["config_version"] != row["connectivity_config_version"]
    ):
        raise SourceConflict("source_not_verified")
    return int(row["config_version"])
