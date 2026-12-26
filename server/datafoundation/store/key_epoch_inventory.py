"""Read-only legacy key inventory for a future rotation preflight (P119 R0).

No callers are registered here. The result is a bounded observation, not a
global consistent snapshot, write authorization, or rotation-completion proof.
Only the public, fixed master-key canary payload is decrypted. Other envelopes
are checked at the authenticated DEK-wrap boundary, never payload plaintext.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from datafoundation.config import Secret
from datafoundation.store.db import Database
from datafoundation.store.sealing import (
    CANARY_NAME,
    CANARY_PLAINTEXT,
    CURRENT_KEK_ID,
    DecryptError,
    Sealed,
    derive_kek,
    platform_aad,
    unseal,
)

Match = Literal["current", "previous", "both", "neither", "invalid"]
Canary = Literal["current", "previous", "both", "neither", "invalid", "missing"]

_MAX_ROWS = 16_384
_MAX_TENANTS = 1_024


class InventoryInvalid(ValueError):
    """Fixed error classification, not an exception carrying a row or secret."""

    def __init__(self) -> None:
        super().__init__("key_inventory_invalid")


@dataclass
class _Counts:
    by_epoch: Counter[int] = field(default_factory=Counter)
    by_match: Counter[Match] = field(default_factory=Counter)

    def add(self, epoch: int | None, match: Match) -> None:
        if epoch is not None:
            self.by_epoch[epoch] += 1
        self.by_match[match] += 1

    def report(self) -> dict[str, object]:
        return {
            "observed": sum(self.by_match.values()),
            "by_epoch": dict(sorted(self.by_epoch.items())),
            "by_wrap_match": dict(sorted(self.by_match.items())),
        }


def _integer(value: object) -> int:
    if type(value) is not int or not 1 <= value < 2**31:
        raise InventoryInvalid()
    return value


def _uuid(value: object) -> UUID:
    if not isinstance(value, UUID):
        raise InventoryInvalid()
    return value


def _bytes(value: object, size: int) -> bytes:
    if not isinstance(value, (bytes, bytearray, memoryview)) or len(value) != size:
        raise InventoryInvalid()
    return bytes(value)


def _legacy_tenant_aad(tenant: UUID, row: Mapping[str, object]) -> bytes:
    # Exact existing 05 §2.3 / 06 §9.1 bytes. No new AAD schema is introduced.
    if _uuid(row.get("tenant_id")) != tenant:
        raise InventoryInvalid()
    kind = row.get("owner_kind")
    if kind not in ("source_credential", "action_params", "lake_catalog_password"):
        raise InventoryInvalid()
    owner = _uuid(row.get("owner_id"))
    if kind == "lake_catalog_password" and owner != tenant:
        raise InventoryInvalid()
    return f"{tenant}|{owner}|{_integer(row.get('version'))}".encode()


def _identity_aad(tenant: UUID, row: Mapping[str, object]) -> bytes:
    # Byte-for-byte match the existing master_sync.material.IdentityBinding.
    # Keep the original digest, run and job binding. No logical row conversion.
    if _uuid(row.get("tenant_id")) != tenant or _integer(row.get("version")) != 1:
        raise InventoryInvalid()
    mapping = _uuid(row.get("master_sync_id"))
    source = _uuid(row.get("source_dataset_id"))
    config = _bytes(row.get("config_digest"), 32)
    identity = _bytes(row.get("identity_digest"), 32)
    run = _uuid(row.get("run_id"))
    job = _uuid(row.get("job_id"))
    return (
        f"df|master-sync-identity|v1|{tenant}|{mapping}|{source}|"
        f"{config.hex()}|{identity.hex()}|{run}|{job}"
    ).encode()


def _platform_aad(row: Mapping[str, object]) -> bytes:
    name = row.get("name")
    if name not in (CANARY_NAME, "zens_client_secret"):
        raise InventoryInvalid()
    # Literal branch avoids trusting input for a new platform secret type.
    return platform_aad(
        CANARY_NAME if name == CANARY_NAME else "zens_client_secret",
        _integer(row.get("version")),
    )


def _wrap_matches(master: Secret, epoch: int, wrapped: bytes, nonce: bytes, aad: bytes) -> bool:
    try:
        # AESGCM authenticates the DEK wrapper. Do not decrypt the associated
        # credential/identity ciphertext and do not return the unwrapped DEK.
        return len(AESGCM(derive_kek(master, epoch)).decrypt(nonce, wrapped, aad)) == 32
    except (InvalidTag, ValueError, TypeError):
        return False


def _match(current_ok: bool, previous_ok: bool) -> Match:
    if current_ok and previous_ok:
        return "both"
    if current_ok:
        return "current"
    if previous_ok:
        return "previous"
    return "neither"


def _epoch(row: Mapping[str, object]) -> int | None:
    try:
        return _integer(row.get("kek_id"))
    except InventoryInvalid:
        return None


def _observe_wrap(
    row: Mapping[str, object], aad: bytes, current: Secret, previous: Secret | None
) -> tuple[int | None, Match]:
    epoch = _epoch(row)
    try:
        if epoch is None:
            raise InventoryInvalid()
        wrapped = _bytes(row.get("wrapped_dek"), 48)
        nonce = _bytes(row.get("dek_nonce"), 12)
    except InventoryInvalid:
        return epoch, "invalid"
    active = _wrap_matches(current, epoch, wrapped, nonce, aad)
    retired = previous is not None and _wrap_matches(previous, epoch, wrapped, nonce, aad)
    return epoch, _match(active, retired)


def _canary(
    row: Mapping[str, object], current: Secret, previous: Secret | None
) -> tuple[int | None, Canary]:
    epoch = _epoch(row)
    try:
        if epoch is None or row.get("name") != CANARY_NAME:
            raise InventoryInvalid()
        aad = _platform_aad(row)
        sealed = Sealed(
            epoch,
            _bytes(row.get("wrapped_dek"), 48),
            _bytes(row.get("dek_nonce"), 12),
            _bytes(row.get("canary_nonce"), 12),
            _bytes(row.get("canary_ciphertext"), len(CANARY_PLAINTEXT) + 16),
        )
    except InventoryInvalid:
        return epoch, "invalid"

    def valid(master: Secret) -> bool:
        try:
            return unseal(master, sealed, aad) == CANARY_PLAINTEXT
        except DecryptError:
            return False

    active = valid(current)
    retired = previous is not None and valid(previous)
    return epoch, _match(active, retired)


def _classify(
    row: Mapping[str, object],
    kind: Literal["platform", "tenant", "identity"],
    current: Secret,
    previous: Secret | None,
    tenant: UUID | None = None,
) -> tuple[int | None, Match]:
    try:
        if kind == "platform":
            aad = _platform_aad(row)
        elif tenant is None:
            raise InventoryInvalid()
        elif kind == "tenant":
            aad = _legacy_tenant_aad(tenant, row)
        else:
            aad = _identity_aad(tenant, row)
    except InventoryInvalid:
        return _epoch(row), "invalid"
    return _observe_wrap(row, aad, current, previous)


async def observe_legacy_key_inventory(
    db: Database,
    current: Secret,
    previous: Secret | None = None,
    *,
    row_limit: int = 4096,
    tenant_limit: int = 512,
) -> dict[str, object]:
    """Bounded RLS-read inventory of all three envelope stores.

    The legacy declared epoch and actual canary/wrapper key match are reported
    separately. Missing canary remains missing; no creation or repair. The
    inventory can report an observed single-generation preflight only when
    every inspected legacy wrap matches the same canary key. Even then, it
    is not a transaction-wide snapshot or rewrap/completion permission.
    """
    if (
        type(row_limit) is not int
        or not 2 <= row_limit <= _MAX_ROWS
        or type(tenant_limit) is not int
        or not 1 <= tenant_limit <= _MAX_TENANTS
        or not isinstance(current, Secret)
        or previous is not None
        and not isinstance(previous, Secret)
    ):
        raise InventoryInvalid()

    remaining = row_limit
    complete = True
    platform, tenant_values, identity_values = _Counts(), _Counts(), _Counts()
    canary_epoch: int | None = None
    canary_status: Canary = "missing"
    touched = 0

    async with db.platform() as tx:
        # Non-canary credential payload and its nonce are not transferred.
        rows = await tx.fetch(
            """SELECT name,version,kek_id,wrapped_dek,dek_nonce,
                      CASE WHEN name='master_key_canary' THEN nonce END AS canary_nonce,
                      CASE WHEN name='master_key_canary' THEN ciphertext END AS canary_ciphertext
               FROM df.platform_secrets ORDER BY name LIMIT $1""",
            remaining + 1,
        )
        for row in rows[:remaining]:
            if row.get("name") == CANARY_NAME:
                canary_epoch, canary_status = _canary(row, current, previous)
            epoch, match = _classify(row, "platform", current, previous)
            platform.add(epoch, match)
        complete = len(rows) <= remaining
        remaining -= min(len(rows), remaining)
        tenants = await tx.fetch(
            "SELECT id FROM df.list_tenants() ORDER BY id LIMIT $1", tenant_limit + 1
        )

    if len(tenants) > tenant_limit:
        complete = False
    for item in tenants[:tenant_limit]:
        if remaining == 0:
            complete = False
            break
        tenant = _uuid(item.get("id"))
        touched += 1
        async with db.in_tenant(tenant) as tx:
            rows = await tx.fetch(
                """SELECT tenant_id,owner_kind,owner_id,version,kek_id,wrapped_dek,dek_nonce
                   FROM df.sealed_secrets WHERE tenant_id=$1 ORDER BY id LIMIT $2""",
                tenant,
                remaining + 1,
            )
            for row in rows[:remaining]:
                epoch, match = _classify(row, "tenant", current, previous, tenant)
                tenant_values.add(epoch, match)
            if len(rows) > remaining:
                complete = False
            remaining -= min(len(rows), remaining)
            if remaining == 0:
                complete = False
                break
            rows = await tx.fetch(
                """SELECT tenant_id,master_sync_id,identity_digest,
                          identity_material_source_dataset_id AS source_dataset_id,
                          identity_material_config_digest AS config_digest,
                          identity_material_run_id AS run_id,
                          identity_material_job_id AS job_id,
                          identity_material_version AS version,
                          identity_material_kek_id AS kek_id,
                          identity_material_wrapped_dek AS wrapped_dek,
                          identity_material_dek_nonce AS dek_nonce
                   FROM df.master_sync_state
                   WHERE tenant_id=$1 AND identity_material_kek_id IS NOT NULL
                   ORDER BY master_sync_id,identity_digest LIMIT $2""",
                tenant,
                remaining + 1,
            )
            for row in rows[:remaining]:
                epoch, match = _classify(row, "identity", current, previous, tenant)
                identity_values.add(epoch, match)
            if len(rows) > remaining:
                complete = False
            remaining -= min(len(rows), remaining)

    counts = (platform, tenant_values, identity_values)
    by_epoch: Counter[int] = Counter()
    by_match: Counter[Match] = Counter()
    for bucket in counts:
        by_epoch.update(bucket.by_epoch)
        by_match.update(bucket.by_match)
    observed = sum(by_match.values())
    consistent = bool(
        complete
        and canary_epoch == CURRENT_KEK_ID
        and canary_status in ("current", "previous")
        and observed > 0
        and dict(by_epoch) == {CURRENT_KEK_ID: observed}
        and dict(by_match) == {canary_status: observed}
    )
    return {
        "legacy_canary_epoch": canary_epoch,
        "canary_key_match": canary_status,
        "tenants_touched": touched,
        "scan_complete_within_limits": complete,
        "platform": platform.report(),
        "tenant_envelopes": tenant_values.report(),
        "master_identity_envelopes": identity_values.report(),
        "by_epoch": dict(sorted(by_epoch.items())),
        "by_wrap_match": dict(sorted(by_match.items())),
        "observed_single_legacy_key": consistent,
        "global_snapshot": False,
        "rotation_verified": False,
    }
