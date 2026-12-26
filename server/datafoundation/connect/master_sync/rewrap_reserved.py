"""Reserved single-row identity DEK maintenance; never registered or dispatched."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from datafoundation.config import Secret
from datafoundation.connect.master_sync.mapping import MappingError, mapping_digest
from datafoundation.connect.master_sync.material import _aad, load_material
from datafoundation.connect.master_sync.spec_codec import parse_spec
from datafoundation.store import Database, Row, StoreError, Tx
from datafoundation.store.sealing import DecryptError, MasterKeyMismatch
from datafoundation.store.tenant_secret_rewrap_reserved import (
    ReservedLease,
    Result,
    RewrapRefused,
    _current_wrapper,
    _lease,
    _ring,
    _same_epoch,
    _valid_id,
)

_WRAP_FIELDS = frozenset(
    {
        "identity_material_kek_id",
        "identity_material_wrapped_dek",
        "identity_material_dek_nonce",
    }
)


@dataclass(frozen=True)
class ReservedIdentity:
    tenant: UUID
    mapping_id: UUID
    digest: bytes


async def _mapping(tx: Tx, item: ReservedIdentity) -> Row:
    active = await tx.fetchval(
        "SELECT id FROM df.tenants WHERE id=$1 AND status='active' FOR SHARE", item.tenant
    )
    if active != item.tenant:
        raise RewrapRefused()
    mapping = await tx.fetchrow(
        """SELECT * FROM df.master_syncs WHERE tenant_id=$1 AND id=$2 FOR SHARE""",
        item.tenant,
        item.mapping_id,
    )
    if mapping is None:
        raise RewrapRefused()
    return mapping


async def _one(
    tx: Tx,
    current: Secret,
    previous: Secret,
    item: ReservedIdentity,
    lease: ReservedLease,
) -> Result:
    await tx.execute("SELECT set_config('lock_timeout','2s',true)")
    await tx.execute("SELECT set_config('statement_timeout','5s',true)")
    initial = await _ring(tx, current, previous)
    await _lease(tx, item.tenant, lease, initial.state.active)
    mapping = await _mapping(tx, item)
    spec = parse_spec(mapping, item.tenant)
    # Identity-bearing rows belong only to an explicitly retained mark mapping.
    # Never adopt unknown, detached, changed or historical binding by guessing.
    if spec.delete_policy.mode != "mark":
        raise RewrapRefused()
    expected_digest = mapping_digest(spec)
    row = await tx.fetchrow(
        """SELECT * FROM df.master_sync_state
           WHERE tenant_id=$1 AND master_sync_id=$2 AND identity_digest=$3 FOR UPDATE""",
        item.tenant,
        item.mapping_id,
        item.digest,
    )
    if row is None or not _valid_id(row["record_id"]):
        raise RewrapRefused()
    material = load_material(row)
    binding, old = material.binding, material.sealed
    if (
        binding.tenant != item.tenant
        or binding.mapping_id != item.mapping_id
        or binding.source_dataset_id != spec.source_dataset_id
        or binding.config_digest != expected_digest
        or binding.identity_digest != item.digest
        or not all(
            _valid_id(x)
            for x in (
                binding.source_dataset_id,
                binding.run_id,
                binding.job_id,
                spec.owner_id,
            )
        )
        or type(old.kek_id) is not int
        or not 1 <= old.kek_id < 2**31
        or len(old.wrapped_dek) != 48
        or len(old.dek_nonce) != 12
        or len(old.nonce) != 12
        or not 16 <= len(old.ciphertext) <= 1048576
    ):
        raise RewrapRefused()
    # Require actual retained terminal run and its original queue binding.
    # No attempt to recover guessed ownership after retention or live dispatch.
    # This narrow component refuses concurrent/incomplete runs; future inventory
    # and retention reconciliation must account for all remaining envelopes.
    origin = await tx.fetchval(
        """SELECT r.id FROM df.master_sync_runs r JOIN df.df_jobs j
             ON j.tenant_id=r.tenant_id AND j.id=r.job_id
           WHERE r.tenant_id=$1 AND r.master_sync_id=$2 AND r.id=$3 AND r.job_id=$4
             AND r.status IN ('succeeded','failed','canceled')
             AND j.kind='master_sync' AND j.target_id=$2
             AND j.status IN ('done','failed','canceled')
             AND j.payload->>'run_id'=$5 AND j.idempotency_key=$6
           FOR SHARE OF r,j""",
        item.tenant,
        item.mapping_id,
        binding.run_id,
        binding.job_id,
        str(binding.run_id),
        f"master_sync:{item.mapping_id}:{binding.run_id}",
    )
    if origin != binding.run_id:
        raise RewrapRefused()
    aad = _aad(binding)
    await _same_epoch(tx, current, previous, initial)
    await _lease(tx, item.tenant, lease, initial.state.active)
    if old.kek_id == initial.state.active:
        _current_wrapper(initial, old, aad)
        await _same_epoch(tx, current, previous, initial)
        await _lease(tx, item.tenant, lease, initial.state.active)
        return "already_current"
    if old.kek_id != initial.previous_epoch:
        raise RewrapRefused()
    new = initial.rewrap_to_active(old, aad)
    if (
        new.kek_id != initial.state.active
        or new.nonce != old.nonce
        or new.ciphertext != old.ciphertext
    ):
        raise RewrapRefused()
    await _lease(tx, item.tenant, lease, initial.state.active)
    changed = await tx.fetchrow(
        """UPDATE df.master_sync_state SET identity_material_kek_id=$12,
             identity_material_wrapped_dek=$13,identity_material_dek_nonce=$14
           WHERE tenant_id=$1 AND master_sync_id=$2 AND identity_digest=$3
             AND identity_material_version=$4 AND identity_material_source_dataset_id=$5
             AND identity_material_config_digest=$6 AND identity_material_run_id=$7
             AND identity_material_job_id=$8 AND identity_material_kek_id=$9
             AND identity_material_wrapped_dek=$10 AND identity_material_dek_nonce=$11
             AND identity_material_nonce=$15 AND identity_material_ciphertext=$16
           RETURNING *""",
        item.tenant,
        item.mapping_id,
        item.digest,
        binding.version,
        binding.source_dataset_id,
        binding.config_digest,
        binding.run_id,
        binding.job_id,
        old.kek_id,
        old.wrapped_dek,
        old.dek_nonce,
        new.kek_id,
        new.wrapped_dek,
        new.dek_nonce,
        old.nonce,
        old.ciphertext,
    )
    if changed is None or set(row.keys()) != set(changed.keys()):
        raise RewrapRefused()
    if (
        changed["identity_material_kek_id"] != new.kek_id
        or changed["identity_material_wrapped_dek"] != new.wrapped_dek
        or changed["identity_material_dek_nonce"] != new.dek_nonce
        or any(changed[k] != row[k] for k in row.keys() if k not in _WRAP_FIELDS)
    ):
        raise RewrapRefused()
    # Actual 0018 identity envelope trigger holds the state lock on UPDATE.
    # Any late epoch/lease mismatch aborts and rolls back the old exact row.
    await _same_epoch(tx, current, previous, initial)
    await _lease(tx, item.tenant, lease, initial.state.active)
    return "rewrapped"


async def rewrap_identity_reserved(
    db: Database,
    current: Secret,
    previous: Secret,
    item: ReservedIdentity,
    lease: ReservedLease,
) -> Result:
    """Wrap-only maintenance. No payload decryption, job/epoch changes or external I/O."""
    if (
        not isinstance(item, ReservedIdentity)
        or not isinstance(lease, ReservedLease)
        or not all(_valid_id(x) for x in (item.tenant, item.mapping_id, lease.job_id))
        or type(item.digest) is not bytes
        or len(item.digest) != 32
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
    except (
        StoreError,
        MappingError,
        DecryptError,
        MasterKeyMismatch,
        KeyError,
        ValueError,
        TypeError,
    ):
        raise RewrapRefused() from None
