"""Reserved, NOT registered: single-row tenant credential DEK rewrap.

This only prepares a reviewed component. It intentionally refuses lake catalog
credentials and suspended tenants; it does not create jobs, change epochs,
bootstrap, prove whole-store completion or allow removal of an old key.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from datafoundation.config import Secret
from datafoundation.store import Database, StoreError, Tx
from datafoundation.store.db import Row
from datafoundation.store.key_epoch import EpochKeyring
from datafoundation.store.key_epoch_db import load_db_keyring
from datafoundation.store.sealing import DecryptError, MasterKeyMismatch, Sealed, derive_kek

OwnerKind = Literal["source_credential", "action_params"]
Result = Literal["rewrapped", "already_current"]


class RewrapRefused(Exception):
    def __init__(self) -> None:
        super().__init__("credential_rewrap_unavailable")


@dataclass(frozen=True)
class ReservedLease:
    job_id: UUID
    locked_by: str
    attempts: int


@dataclass(frozen=True)
class ReservedEnvelope:
    tenant: UUID
    secret_id: UUID
    owner_kind: OwnerKind
    owner_id: UUID
    version: int


def _valid_id(value: object) -> bool:
    return isinstance(value, UUID) and value.int != 0


async def _ring(tx: Tx, current: Secret, previous: Secret) -> EpochKeyring:
    try:
        ring = await load_db_keyring(tx, current, previous, for_write=True)
    except (DecryptError, MasterKeyMismatch):
        raise RewrapRefused() from None
    if (
        not isinstance(ring, EpochKeyring)
        or ring.state.phase != "rewrapping"
        or ring.current_epoch != ring.state.active
        or ring.previous is None
        or ring.previous_epoch != ring.state.other
    ):
        raise RewrapRefused()
    return ring


async def _lease(tx: Tx, tenant: UUID, lease: ReservedLease, active_epoch: int) -> None:
    # Existing 08 §8.9 per-tenant job identity. No invented target_id/payload
    # contract. The trusted scheduler must eventually prove its own rollout.
    found = await tx.fetchval(
        """SELECT id FROM df.df_jobs
            WHERE tenant_id=$1 AND id=$2 AND kind='credential_rewrap'
              AND status='running' AND locked_by=$3 AND attempts=$4
              AND locked_until>=clock_timestamp() AND idempotency_key=$5
            FOR SHARE""",
        tenant,
        lease.job_id,
        lease.locked_by,
        lease.attempts,
        f"rewrap:{active_epoch}:{tenant}",
    )
    if found != lease.job_id:
        raise RewrapRefused()


async def _owner(tx: Tx, item: ReservedEnvelope) -> None:
    # Lease -> tenant -> owner -> envelope. No wait across external I/O.
    # Suspended tenants have no proved existing credential_rewrap claim path.
    active = await tx.fetchval(
        "SELECT id FROM df.tenants WHERE id=$1 AND status='active' FOR SHARE",
        item.tenant,
    )
    if active != item.tenant:
        raise RewrapRefused()
    if item.owner_kind == "source_credential":
        found = await tx.fetchval(
            """SELECT id FROM df.sources WHERE tenant_id=$1 AND id=$2
                 AND credential_version=$3 AND lifecycle IN ('draft','enabled','disabled')
                 AND (type IN ('postgresql','mysql','sqlserver')
                      OR (type='http_api'
                          AND config->'auth'->>'type' IN (
                              'api_key','bearer','basic','oauth2_client_credentials')
                          AND jsonb_typeof(config->'auth'->'secret')='string'
                          AND config->'auth'->>'secret' <> ''))
               FOR SHARE""",
            item.tenant,
            item.owner_id,
            item.version,
        )
    elif item.owner_kind == "action_params":
        # Retained terminal parameters are eligible only while the actual
        # owning run still refers to this precise envelope/version.
        found = await tx.fetchval(
            """SELECT id FROM df.action_runs WHERE tenant_id=$1 AND id=$2
                 AND action_version=$3 AND params_secret_id=$4 FOR SHARE""",
            item.tenant,
            item.owner_id,
            item.version,
            item.secret_id,
        )
    else:
        raise RewrapRefused()
    if found != item.owner_id:
        raise RewrapRefused()


def _value(row: Row, item: ReservedEnvelope) -> Sealed:
    try:
        epoch = row["kek_id"]
        if (
            row["id"] != item.secret_id
            or row["tenant_id"] != item.tenant
            or row["owner_kind"] != item.owner_kind
            or row["owner_id"] != item.owner_id
            or type(row["version"]) is not int
            or row["version"] != item.version
            or row["alg"] != "A256GCM"
            or type(epoch) is not int
            or not 1 <= epoch < 2**31
            or not isinstance(row["created_at"], datetime)
            or not isinstance(row["updated_at"], datetime)
        ):
            raise RewrapRefused()
        wrapped, dek_nonce, nonce, ciphertext = (
            row["wrapped_dek"],
            row["dek_nonce"],
            row["nonce"],
            row["ciphertext"],
        )
        if (
            type(wrapped) is not bytes
            or type(dek_nonce) is not bytes
            or type(nonce) is not bytes
            or type(ciphertext) is not bytes
            or len(wrapped) != 48
            or len(dek_nonce) != 12
            or len(nonce) != 12
            or not 17 <= len(ciphertext) <= 262144
        ):
            raise RewrapRefused()
        return Sealed(epoch, wrapped, dek_nonce, nonce, ciphertext)
    except (KeyError, TypeError, ValueError):
        raise RewrapRefused() from None


def _current_wrapper(ring: EpochKeyring, value: Sealed, aad: bytes) -> None:
    """Authenticate just the already-current DEK wrapper, not the payload."""
    try:
        dek = AESGCM(derive_kek(ring.current, value.kek_id)).decrypt(
            value.dek_nonce, value.wrapped_dek, aad
        )
        if len(dek) != 32:
            raise ValueError
    except (InvalidTag, ValueError):
        raise RewrapRefused() from None


async def _same_epoch(tx: Tx, current: Secret, previous: Secret, initial: EpochKeyring) -> None:
    latest = await _ring(tx, current, previous)
    if (
        latest.state != initial.state
        or latest.current_epoch != initial.current_epoch
        or latest.previous_epoch != initial.previous_epoch
    ):
        raise RewrapRefused()


async def _one(
    tx: Tx,
    current: Secret,
    previous: Secret,
    item: ReservedEnvelope,
    lease: ReservedLease,
) -> Result:
    # Local-only bounded metadata locks; never change server-wide settings.
    await tx.execute("SELECT set_config('lock_timeout','2s',true)")
    await tx.execute("SELECT set_config('statement_timeout','5s',true)")
    initial = await _ring(tx, current, previous)
    await _lease(tx, item.tenant, lease, initial.state.active)
    await _owner(tx, item)
    row = await tx.fetchrow(
        """SELECT id,tenant_id,owner_kind,owner_id,version,alg,kek_id,wrapped_dek,
                  dek_nonce,nonce,ciphertext,created_at,updated_at
             FROM df.sealed_secrets WHERE tenant_id=$1 AND id=$2
                    AND owner_kind=$3 AND owner_id=$4 AND version=$5
             FOR UPDATE""",
        item.tenant,
        item.secret_id,
        item.owner_kind,
        item.owner_id,
        item.version,
    )
    if row is None:
        raise RewrapRefused()
    old = _value(row, item)
    aad = f"{item.tenant}|{item.owner_id}|{item.version}".encode()
    # Locks were acquired after our initial state observation. Never use
    # stale key material merely because the current row says an epoch number.
    await _same_epoch(tx, current, previous, initial)
    await _lease(tx, item.tenant, lease, initial.state.active)
    if old.kek_id == initial.state.active:
        _current_wrapper(initial, old, aad)
        await _same_epoch(tx, current, previous, initial)
        await _lease(tx, item.tenant, lease, initial.state.active)
        return "already_current"
    if old.kek_id != initial.previous_epoch:
        raise RewrapRefused()
    try:
        new = initial.rewrap_to_active(old, aad)
    except (DecryptError, MasterKeyMismatch, ValueError):
        raise RewrapRefused() from None
    if (
        new.kek_id != initial.state.active
        or new.nonce != old.nonce
        or new.ciphertext != old.ciphertext
    ):
        raise RewrapRefused()

    # Exact old-envelope CAS; parameters only, never format encrypted data
    # into SQL text or emit it. 0018 takes the epoch-state share lock on
    # the envelope change. Explicit post-read catches phase/generation drift
    # if active epoch remained the same; exception rolls back the transaction.
    await _lease(tx, item.tenant, lease, initial.state.active)
    updated = await tx.fetchrow(
        """UPDATE df.sealed_secrets SET kek_id=$6,wrapped_dek=$7,dek_nonce=$8
             WHERE tenant_id=$1 AND id=$2 AND owner_kind=$3 AND owner_id=$4
               AND version=$5 AND alg='A256GCM' AND kek_id=$9
               AND wrapped_dek=$10 AND dek_nonce=$11 AND nonce=$12
               AND ciphertext=$13 AND created_at=$14 AND updated_at=$15
             RETURNING id,tenant_id,owner_kind,owner_id,version,alg,kek_id,wrapped_dek,
                       dek_nonce,nonce,ciphertext,created_at,updated_at""",
        item.tenant,
        item.secret_id,
        item.owner_kind,
        item.owner_id,
        item.version,
        new.kek_id,
        new.wrapped_dek,
        new.dek_nonce,
        old.kek_id,
        old.wrapped_dek,
        old.dek_nonce,
        old.nonce,
        old.ciphertext,
        row["created_at"],
        row["updated_at"],
    )
    if (
        updated is None
        or _value(updated, item) != new
        or updated["created_at"] != row["created_at"]
        or updated["updated_at"] != row["updated_at"]
    ):
        raise RewrapRefused()
    await _same_epoch(tx, current, previous, initial)
    await _lease(tx, item.tenant, lease, initial.state.active)
    return "rewrapped"


async def rewrap_one_reserved(
    db: Database,
    current: Secret,
    previous: Secret,
    item: ReservedEnvelope,
    lease: ReservedLease,
) -> Result:
    """A single transaction owned by this reserved helper; no production caller.

    Returned result authenticates a DEK wrapper at the observed epoch, not
    business ciphertext contents, global readiness, job completion or rotation.
    """
    if (
        not isinstance(item, ReservedEnvelope)
        or not isinstance(lease, ReservedLease)
        or not all(_valid_id(x) for x in (item.tenant, item.secret_id, item.owner_id, lease.job_id))
        or item.owner_kind not in ("source_credential", "action_params")
        or type(item.version) is not int
        or not 1 <= item.version < 2**31
        or type(lease.attempts) is not int
        or not 1 <= lease.attempts < 2**31
        or not isinstance(lease.locked_by, str)
        or not 1 <= len(lease.locked_by) <= 256
        or not lease.locked_by.isprintable()
        or not isinstance(current, Secret)
        or not isinstance(previous, Secret)
    ):
        raise RewrapRefused()
    try:
        async with db.in_tenant(item.tenant) as tx:
            return await _one(tx, current, previous, item, lease)
    except StoreError:
        raise RewrapRefused() from None
