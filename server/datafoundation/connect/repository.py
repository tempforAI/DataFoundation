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
from datafoundation.store.sealing import Sealed

from .credentials import seal_password, unseal_password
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
) -> UUID:
    source = uuid4()
    sealed = seal_password(master, tenant, source, 1, password) if password is not None else None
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
        or row["lifecycle"] not in ("draft", "disabled")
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
        await _write(
            tx, tenant, source, version, seal_password(master, tenant, source, version, password)
        )
    await tx.execute(
        """UPDATE df.sources SET credential_version=$3,config_version=config_version+1,
        connectivity_status='unknown',connectivity_category='',connectivity_checked_at=NULL,
        connectivity_config_version=NULL,discovery_status=CASE WHEN discovery_status='never'
        THEN 'never' ELSE 'stale' END,updated_at=clock_timestamp()
        WHERE tenant_id=$1 AND id=$2""",
        tenant,
        source,
        version,
    )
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
    return unseal_password(master, tenant, source, expected_credential_version, sealed)
