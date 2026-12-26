"""Private typed evidence for a future offline owner journal coordinator.

These values are observations, not capabilities or authorization. The actual
owner-only SQL adapter must produce claim/start from committed 0020 functions,
never deserialize them from a caller. No registration or activation exists.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from .sealing import Sealed

_NONCE = re.compile(r"df-lake-c-[0-9a-f]{32}")


class JournalEvidenceError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("lake journal evidence unavailable")


def _positive(value: object, maximum: int = (1 << 63) - 1) -> bool:
    return type(value) is int and 1 <= value <= maximum


def _uuid(value: object) -> bool:
    return isinstance(value, UUID) and value.int != 0


def _timestamp(value: object) -> bool:
    return isinstance(value, datetime) and value.utcoffset() is not None


def envelope_fingerprint(value: Sealed) -> bytes:
    # Exact immutable encrypted-envelope algorithm in migration 0020.
    return hashlib.sha256(
        value.wrapped_dek + value.dek_nonce + value.nonce + value.ciphertext
    ).digest()


@dataclass(frozen=True, repr=False)
class JournalPhysical:
    system_identifier: int
    database_oid: int
    role_oid: int
    schema_oid: int

    def __post_init__(self) -> None:
        if (
            type(self.system_identifier) is not int
            or not -(1 << 63) <= self.system_identifier < (1 << 63)
            or self.system_identifier == 0
            or not all(
                _positive(value, (1 << 32) - 1)
                for value in (self.database_oid, self.role_oid, self.schema_oid)
            )
        ):
            raise JournalEvidenceError()


@dataclass(frozen=True, repr=False)
class ClaimedInitialization:
    """Exact matched generation/claim after confirmed owner commit."""

    tenant_id: UUID
    generation: UUID
    attempt_id: UUID
    nonce: str = field(repr=False)
    physical: JournalPhysical
    key_epoch_generation: int
    credential_id: UUID
    credential_version: int
    credential_updated_at: datetime
    credential_kek_id: int
    credential_fingerprint: bytes = field(repr=False)
    tenant_updated_at: datetime
    catalog_updated_at: datetime
    revision: int = 1

    def __post_init__(self) -> None:
        if (
            not all(
                _uuid(value)
                for value in (self.tenant_id, self.generation, self.attempt_id, self.credential_id)
            )
            or type(self.nonce) is not str
            or not _NONCE.fullmatch(self.nonce)
            or type(self.physical) is not JournalPhysical
            or not _positive(self.key_epoch_generation)
            or not _positive(self.credential_version, (1 << 31) - 1)
            or not _positive(self.credential_kek_id, (1 << 31) - 1)
            or type(self.credential_fingerprint) is not bytes
            or len(self.credential_fingerprint) != 32
            or not all(
                _timestamp(value)
                for value in (
                    self.credential_updated_at,
                    self.tenant_updated_at,
                    self.catalog_updated_at,
                )
            )
            or type(self.revision) is not int
            or self.revision != 1
        ):
            raise JournalEvidenceError()


@dataclass(frozen=True, repr=False)
class LiveInitializationGuard:
    """PID and backend start observed on the actual held TLS tenant session."""

    tenant_id: UUID
    physical: JournalPhysical
    pid: int
    backend_started_at: datetime

    def __post_init__(self) -> None:
        if (
            not _uuid(self.tenant_id)
            or type(self.physical) is not JournalPhysical
            or not _positive(self.pid, (1 << 31) - 1)
            or not _timestamp(self.backend_started_at)
        ):
            raise JournalEvidenceError()


@dataclass(frozen=True, repr=False)
class CommittedNativeStart:
    """Exact mark_started result, usable only after a separate owner commit."""

    claim: ClaimedInitialization
    guard: LiveInitializationGuard
    revision: int

    def __post_init__(self) -> None:
        if (
            type(self.claim) is not ClaimedInitialization
            or type(self.guard) is not LiveInitializationGuard
            or self.guard.tenant_id != self.claim.tenant_id
            or self.guard.physical != self.claim.physical
            or type(self.revision) is not int
            or self.revision != self.claim.revision + 1
        ):
            raise JournalEvidenceError()


@dataclass(frozen=True, repr=False)
class ObservedPristineInventory:
    """Future complete native/descriptor observation, NOT an attestation producer.

    This carrier is intentionally not wired to mark_attached. The actual
    locked native inventory reader must first prove complete, pristine tables,
    historic metadata, inline rows and files rather than supply zeros.
    """

    snapshot_id: int
    inventory_sha256: bytes = field(repr=False)
    lake_dev: int
    lake_ino: int
    files_dev: int
    files_ino: int

    def __post_init__(self) -> None:
        u64 = (1 << 64) - 1
        if (
            type(self.snapshot_id) is not int
            or not 0 <= self.snapshot_id < (1 << 63)
            or type(self.inventory_sha256) is not bytes
            or len(self.inventory_sha256) != 32
            or not all(
                type(value) is int and 0 <= value <= u64
                for value in (self.lake_dev, self.files_dev)
            )
            or not all(_positive(value, u64) for value in (self.lake_ino, self.files_ino))
        ):
            raise JournalEvidenceError()
