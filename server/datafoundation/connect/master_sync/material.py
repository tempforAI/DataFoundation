"""Optional sealed identity material; SHA digests are never inverted."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from uuid import UUID

from datafoundation.connect.master_sync.conversion import _normalized_key
from datafoundation.connect.master_sync.mapping import MappingError, MappingSpec, mapping_digest
from datafoundation.connect.master_sync.planner import PreparedRow
from datafoundation.store.db import Row
from datafoundation.store.key_epoch_db import DbKeyring
from datafoundation.store.sealing import DecryptError, MasterKeyMismatch, Sealed


@dataclass(frozen=True)
class IdentityBinding:
    tenant: UUID
    mapping_id: UUID
    source_dataset_id: UUID
    config_digest: bytes
    identity_digest: bytes
    run_id: UUID
    job_id: UUID
    version: int = 1


def _aad(binding: IdentityBinding) -> bytes:
    if (
        binding.version != 1
        or len(binding.config_digest) != 32
        or len(binding.identity_digest) != 32
    ):
        raise MappingError("identity_material_unavailable")
    return (
        f"df|master-sync-identity|v{binding.version}|{binding.tenant}|{binding.mapping_id}|"
        f"{binding.source_dataset_id}|{binding.config_digest.hex()}|"
        f"{binding.identity_digest.hex()}|{binding.run_id}|{binding.job_id}"
    ).encode()


def _check_identity(data: Mapping[str, object], spec: MappingSpec, digest: bytes) -> None:
    keys = [p.property for p in spec.identity_parts]
    if set(data) != set(keys):
        raise MappingError("identity_material_unavailable")
    try:
        expected = hashlib.sha256(
            "\x1f".join(_normalized_key(data[k]) for k in keys).encode()
        ).digest()
    except MappingError as exc:
        raise MappingError("identity_material_unavailable") from exc
    if expected != digest:
        raise MappingError("identity_material_unavailable")


@dataclass(frozen=True)
class IdentityMaterial:
    binding: IdentityBinding
    sealed: Sealed = field(repr=False)

    def sql_values(self) -> tuple[object, ...]:
        b, s = self.binding, self.sealed
        return (
            b.version,
            b.source_dataset_id,
            b.config_digest,
            b.run_id,
            b.job_id,
            s.kek_id,
            s.wrapped_dek,
            s.dek_nonce,
            s.nonce,
            s.ciphertext,
        )


def seal_identity(
    ring: DbKeyring,
    spec: MappingSpec,
    row: PreparedRow,
    run: UUID,
    job: UUID,
) -> IdentityMaterial:
    identity = {
        p.property: row.data[p.property] for p in spec.identity_parts if p.property in row.data
    }
    _check_identity(identity, spec, row.identity_digest)
    binding = IdentityBinding(
        spec.tenant_id,
        spec.id,
        spec.source_dataset_id,
        mapping_digest(spec),
        row.identity_digest,
        run,
        job,
    )
    try:
        plain = json.dumps(
            identity, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False
        ).encode()
    except (TypeError, ValueError) as exc:
        raise MappingError("identity_material_unavailable") from exc
    if len(plain) > 1048560:
        raise MappingError("identity_material_unavailable")
    try:
        return IdentityMaterial(binding, ring.seal_active(plain, _aad(binding)))
    except (DecryptError, MasterKeyMismatch):
        raise MappingError("identity_material_unavailable") from None


def load_material(row: Row) -> IdentityMaterial:
    try:
        if row["identity_material_version"] is None:
            raise ValueError
        binding = IdentityBinding(
            row["tenant_id"],
            row["master_sync_id"],
            row["identity_material_source_dataset_id"],
            bytes(row["identity_material_config_digest"]),
            bytes(row["identity_digest"]),
            row["identity_material_run_id"],
            row["identity_material_job_id"],
            row["identity_material_version"],
        )
        sealed = Sealed(
            row["identity_material_kek_id"],
            bytes(row["identity_material_wrapped_dek"]),
            bytes(row["identity_material_dek_nonce"]),
            bytes(row["identity_material_nonce"]),
            bytes(row["identity_material_ciphertext"]),
        )
        return IdentityMaterial(binding, sealed)
    except (KeyError, TypeError, ValueError) as exc:
        raise MappingError("identity_material_unavailable") from exc


def open_identity(
    ring: DbKeyring,
    spec: MappingSpec,
    material: IdentityMaterial,
    expected_digest: bytes,
) -> dict[str, object]:
    b = material.binding
    if (
        b.tenant != spec.tenant_id
        or b.mapping_id != spec.id
        or b.source_dataset_id != spec.source_dataset_id
        or b.config_digest != mapping_digest(spec)
        or b.identity_digest != expected_digest
    ):
        raise MappingError("identity_material_unavailable")
    try:
        data = json.loads(ring.open(material.sealed, _aad(b)))
    except (DecryptError, MasterKeyMismatch, UnicodeError, ValueError, TypeError) as exc:
        raise MappingError("identity_material_unavailable") from exc
    if not isinstance(data, dict):
        raise MappingError("identity_material_unavailable")
    _check_identity(data, spec, expected_digest)
    return dict(data)
