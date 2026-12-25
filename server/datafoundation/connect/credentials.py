"""Tenant/source/version-bound database credential sealing (06 §9.1)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from uuid import UUID

from datafoundation.config import Secret
from datafoundation.store.db import Tx
from datafoundation.store.key_epoch_db import DbKeyring, LegacyKeyring, load_db_keyring
from datafoundation.store.sealing import DecryptError, MasterKeyMismatch, Sealed

from .source import database_password


def credential_aad(tenant_id: UUID, source_id: UUID, version: int) -> bytes:
    if (
        not isinstance(tenant_id, UUID)
        or not isinstance(source_id, UUID)
        or type(version) is not int
        or version < 1
    ):
        raise ValueError("invalid credential identity")
    return f"{tenant_id}|{source_id}|{version}".encode()


def seal_password(
    ring: DbKeyring, tenant_id: UUID, source_id: UUID, version: int, password: Secret
) -> Sealed:
    data = json.dumps({"password": password.reveal()}, ensure_ascii=False).encode()
    return ring.seal_active(data, credential_aad(tenant_id, source_id, version))


def unseal_password(
    ring: DbKeyring, tenant_id: UUID, source_id: UUID, version: int, sealed: Sealed
) -> Secret:
    try:
        data = json.loads(ring.open(sealed, credential_aad(tenant_id, source_id, version)))
        return database_password(data)
    except Exception:
        raise DecryptError("credential unavailable") from None


@dataclass(frozen=True)
class CredentialEpoch:
    """Non-secret local cache/operation witness, never an authorization grant."""

    phase: str
    generation: int
    active: int
    current: int | None
    previous: int | None


async def credential_ring(
    tx: Tx, master: Secret, previous: Secret | None = None, *, for_write: bool = False
) -> DbKeyring:
    try:
        ring = await load_db_keyring(tx, master, previous, for_write=for_write)
        if isinstance(ring, LegacyKeyring) and not ring.canary_verified:
            raise MasterKeyMismatch("master_key_mismatch")
        return ring
    except MasterKeyMismatch:
        raise DecryptError("credential unavailable") from None


def epoch_witness(ring: DbKeyring) -> CredentialEpoch:
    if isinstance(ring, LegacyKeyring):
        if not ring.canary_verified:
            raise DecryptError("credential unavailable")
        return CredentialEpoch(
            "legacy_unverified",
            ring.generation,
            1,
            1 if ring.current_authenticated else None,
            None if ring.current_authenticated else 1,
        )
    return CredentialEpoch(
        ring.state.phase,
        ring.state.generation,
        ring.state.active,
        ring.current_epoch,
        ring.previous_epoch,
    )


async def read_credential_epoch(
    tx: Tx, master: Secret, previous: Secret | None = None, *, for_write: bool = False
) -> CredentialEpoch:
    return epoch_witness(await credential_ring(tx, master, previous, for_write=for_write))
