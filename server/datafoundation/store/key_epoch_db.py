"""Transaction-local DB-backed epoch selection, using the 0018 write fence.

A single read statement obtains the phase and only its required canaries.
The ordinary app role has no state-table UPDATE permission, so this is not
a FOR SHARE read and does not hold an epoch-state lock before encryption.
The existing 0018 envelope triggers acquire that lock at the actual write
and reject a nonactive epoch if the operator advanced the state in between.

Call seal_for_write in the same short Tx as the actual envelope INSERT/UPDATE.
No method here writes the registry, auto-adopts legacy data, creates a canary,
activates an epoch, changes configuration or coordinates rotation.
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass, field
from typing import Literal, cast

from datafoundation.config import Secret
from datafoundation.store.db import Row, Tx
from datafoundation.store.key_epoch import (
    EpochCanary,
    EpochKeyring,
    EpochPhase,
    EpochState,
    resolve_keyring,
)
from datafoundation.store.sealing import CURRENT_KEK_ID, MasterKeyMismatch, Sealed, seal, unseal


def _mismatch() -> MasterKeyMismatch:
    return MasterKeyMismatch("master_key_mismatch")


@dataclass(frozen=True)
class LegacyKeyring:
    """One observed legacy canary, not proof of a consistent legacy inventory."""

    generation: int
    canary_verified: bool
    current_authenticated: bool
    _key: Secret | None = field(repr=False, compare=False)
    phase: Literal["legacy_unverified"] = "legacy_unverified"
    rotation_verified: Literal[False] = False

    @property
    def writable(self) -> bool:
        return self.canary_verified and self.current_authenticated and self._key is not None

    def open(self, value: Sealed, aad: bytes) -> bytes:
        # Legacy same-epoch mixed-key data is an explicit R0/operator problem.
        # Never try a second key on failure, and no row-declared epoch lookup
        # outside the legacy epoch1 canary.
        if not self.canary_verified or self._key is None or value.kek_id != 1:
            raise _mismatch()
        return unseal(self._key, value, aad)

    def seal_active(self, plaintext: bytes, aad: bytes) -> Sealed:
        if not self.writable or self._key is None or CURRENT_KEK_ID != 1:
            raise _mismatch()
        return seal(self._key, plaintext, aad, 1)


DbKeyring = EpochKeyring | LegacyKeyring


_SQL = """
SELECT s.phase,s.active_kek_id,s.other_kek_id,s.generation,
       COALESCE(c.kek_id,p.kek_id) AS canary_epoch,
       COALESCE(c.version,p.version) AS canary_version,
       COALESCE(c.wrapped_dek,p.wrapped_dek) AS canary_wrapped_dek,
       COALESCE(c.dek_nonce,p.dek_nonce) AS canary_dek_nonce,
       COALESCE(c.nonce,p.nonce) AS canary_nonce,
       COALESCE(c.ciphertext,p.ciphertext) AS canary_ciphertext
FROM df.key_epoch_state s
LEFT JOIN df.key_epoch_canaries c
 ON s.phase<>'legacy_unverified' AND c.kek_id IN (s.active_kek_id,s.other_kek_id)
LEFT JOIN df.platform_secrets p
 ON s.phase='legacy_unverified' AND p.name='master_key_canary' AND p.alg='A256GCM'
WHERE s.singleton=true
ORDER BY c.kek_id
"""


def _canary(row: Row) -> EpochCanary:
    epoch = row["canary_epoch"]
    return EpochCanary(
        epoch,
        row["canary_version"],
        Sealed(
            epoch,
            bytes(row["canary_wrapped_dek"]),
            bytes(row["canary_dek_nonce"]),
            bytes(row["canary_nonce"]),
            bytes(row["canary_ciphertext"]),
        ),
    )


def _legacy(rows: list[Row], current: Secret, previous: Secret | None) -> LegacyKeyring:
    row = rows[0]
    if (
        len(rows) != 1
        or row["generation"] != 1
        or row["active_kek_id"] is not None
        or row["other_kek_id"] is not None
    ):
        raise _mismatch()
    if row["canary_epoch"] is None:
        # First-start bootstrap is a separate, existing explicitly permitted
        # path. This read-only resolver cannot synthesize a canary.
        return LegacyKeyring(1, False, False, None)
    try:
        observed = _canary(row)
        if observed.epoch != 1:
            return LegacyKeyring(1, False, False, None)
        current_matches = observed.matches(current)
        previous_matches = previous is not None and observed.matches(previous)
        if current_matches and not previous_matches:
            return LegacyKeyring(1, True, True, current)
        if previous_matches and not current_matches:
            return LegacyKeyring(1, True, False, previous)
    except (MasterKeyMismatch, KeyError, TypeError, ValueError):
        pass
    return LegacyKeyring(1, False, False, None)


async def load_db_keyring(
    tx: Tx, current: Secret, previous: Secret | None = None, *, for_write: bool = False
) -> DbKeyring:
    """Resolve actual DB snapshot; for_write refuses unverifiable/standby keys.

    This reads only fixed platform canaries and never selects user envelopes.
    Store failures remain store failures; invalid cryptographic state is
    classified without exposing row contents or credential values.
    """
    if previous is not None and hmac.compare_digest(current.reveal(), previous.reveal()):
        raise _mismatch()
    rows = await tx.fetch(_SQL)
    if not rows:
        raise _mismatch()
    try:
        row = rows[0]
        phase = row["phase"]
        if phase == "legacy_unverified":
            ring: DbKeyring = _legacy(rows, current, previous)
        else:
            state = EpochState(
                cast(EpochPhase, phase),
                row["active_kek_id"],
                row["other_kek_id"],
                row["generation"],
            )
            canaries: dict[int, EpochCanary] = {}
            for item in rows:
                if (
                    item["phase"],
                    item["active_kek_id"],
                    item["other_kek_id"],
                    item["generation"],
                ) != (state.phase, state.active, state.other, state.generation):
                    raise _mismatch()
                c = _canary(item)
                if c.epoch in canaries:
                    raise _mismatch()
                canaries[c.epoch] = c
            ring = resolve_keyring(state, canaries, current, previous)
    except (KeyError, TypeError, ValueError):
        raise _mismatch() from None
    if for_write and not ring.writable:
        raise _mismatch()
    return ring


async def seal_for_write(
    tx: Tx, current: Secret, plaintext: bytes, aad: bytes, *, previous: Secret | None = None
) -> Sealed:
    """Use within the actual writer's Tx: 0018 prevents stale active-epoch commit."""
    ring = await load_db_keyring(tx, current, previous, for_write=True)
    return ring.seal_active(plaintext, aad)


async def open_for_read(
    tx: Tx, current: Secret, value: Sealed, aad: bytes, *, previous: Secret | None = None
) -> bytes:
    ring = await load_db_keyring(tx, current, previous)
    return ring.open(value, aad)
