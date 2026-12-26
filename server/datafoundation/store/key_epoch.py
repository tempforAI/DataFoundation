"""Source-only key epoch resolver for a future fenced rotation lifecycle.

It is not called by any existing reader, writer, startup or CLI.  The future
DB registry must prove its phase/generation and canaries in a short locked
transaction; epoch resolution does not establish that older writers drained,
all tenant stores were rewrapped, or previous keys may be removed.
"""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from datafoundation.config import Secret
from datafoundation.store.sealing import (
    CANARY_NAME,
    CANARY_PLAINTEXT,
    DecryptError,
    MasterKeyMismatch,
    Sealed,
    platform_aad,
    rewrap_dek,
    seal,
    unseal,
)

EpochPhase = Literal["stable", "prepared", "rewrapping", "verified"]


def _mismatch() -> MasterKeyMismatch:
    return MasterKeyMismatch("master_key_mismatch")


def _epoch(value: object) -> int:
    if type(value) is not int or not 1 <= value < 2**31:
        raise _mismatch()
    return value


def canary_name(epoch: int) -> str:
    checked = _epoch(epoch)
    return CANARY_NAME if checked == 1 else f"master_key_canary_epoch_{checked}"


@dataclass(frozen=True)
class EpochState:
    phase: EpochPhase
    active: int
    other: int | None
    generation: int

    def __post_init__(self) -> None:
        active = _epoch(self.active)
        if type(self.generation) is not int or not 1 <= self.generation < 2**63:
            raise _mismatch()
        if self.phase == "stable" and self.other is None:
            return
        if self.phase == "prepared" and _epoch(self.other) == active + 1:
            return
        if self.phase in ("rewrapping", "verified") and _epoch(self.other) == active - 1:
            return
        raise _mismatch()


@dataclass(frozen=True)
class EpochCanary:
    epoch: int
    version: int
    sealed: Sealed = field(repr=False)

    def __post_init__(self) -> None:
        if (
            _epoch(self.epoch) != _epoch(self.sealed.kek_id)
            or type(self.version) is not int
            or self.version != 1
            or len(self.sealed.wrapped_dek) != 48
            or len(self.sealed.dek_nonce) != 12
            or len(self.sealed.nonce) != 12
            or len(self.sealed.ciphertext) != len(CANARY_PLAINTEXT) + 16
        ):
            raise _mismatch()

    def matches(self, secret: Secret) -> bool:
        try:
            plain = unseal(secret, self.sealed, platform_aad(canary_name(self.epoch), self.version))
            return hmac.compare_digest(plain, CANARY_PLAINTEXT)
        except (DecryptError, ValueError):
            return False


@dataclass(frozen=True)
class EpochKeyring:
    """Verified in-memory keys, never a serializable registry or durable grant."""

    state: EpochState
    current_epoch: int
    previous_epoch: int | None
    current: Secret = field(repr=False)
    previous: Secret | None = field(repr=False)

    @property
    def writable(self) -> bool:
        return self.current_epoch == self.state.active

    def _read_key(self, epoch: int) -> Secret:
        wanted = _epoch(epoch)
        if self.state.phase != "rewrapping" and wanted != self.state.active:
            # A candidate canary in preparation or a historical key after the
            # verified zero-old transition is not a live business-row epoch.
            raise _mismatch()
        if wanted == self.current_epoch:
            return self.current
        if wanted == self.previous_epoch and self.previous is not None:
            return self.previous
        raise _mismatch()

    def open(self, value: Sealed, aad: bytes) -> bytes:
        # A declared epoch selects exactly one verified key.  Never try another
        # key on decryption failure (mixed legacy epoch requires R0 resolution).
        return unseal(self._read_key(value.kek_id), value, aad)

    def seal_active(self, plaintext: bytes, aad: bytes) -> Sealed:
        if not self.writable:
            raise _mismatch()
        # PREVIOUS only reads/rewraps old material, not new writes. A prepared
        # future node carrying K2+K1 is read-only until the DB activation CAS.
        return seal(self.current, plaintext, aad, self.state.active)

    def rewrap_to_active(self, value: Sealed, aad: bytes) -> Sealed:
        if (
            self.state.phase != "rewrapping"
            or not self.writable
            or self.previous is None
            or self.previous_epoch != self.state.other
            or value.kek_id != self.previous_epoch
        ):
            raise _mismatch()
        return rewrap_dek(self.previous, self.current, value, aad, self.state.active)


def resolve_keyring(
    state: EpochState,
    canaries: Mapping[int, EpochCanary],
    current: Secret,
    previous: Secret | None = None,
) -> EpochKeyring:
    """Resolve one allowed key per epoch from the registry's exact canaries.

    During preparation K1-only old nodes may continue to write K1; new K2+K1
    nodes can read both verified epochs but must not wrap with K1. During active
    rewrap require both keys so partial old-data reads cannot appear healthy.
    The verified phase may receive K2-only only *after* future actual zero-old
    proof and authorization is persisted; this helper does not create a phase.
    """
    expected = {state.active} if state.other is None else {state.active, state.other}
    if set(canaries) != expected or any(
        _epoch(epoch) != row.epoch for epoch, row in canaries.items()
    ):
        raise _mismatch()
    if previous is not None and hmac.compare_digest(current.reveal(), previous.reveal()):
        raise _mismatch()
    current_matches = [epoch for epoch, canary in canaries.items() if canary.matches(current)]
    previous_matches = (
        []
        if previous is None
        else [epoch for epoch, canary in canaries.items() if canary.matches(previous)]
    )
    if len(current_matches) != 1 or len(previous_matches) > 1:
        raise _mismatch()
    current_epoch = current_matches[0]
    previous_epoch = previous_matches[0] if previous_matches else None
    if previous_epoch == current_epoch or (
        previous is not None and previous_epoch is None and state.other is not None
    ):
        raise _mismatch()
    if state.phase == "stable":
        if current_epoch != state.active:
            raise _mismatch()
        # A configured historical backup key is not a key for live rows.
        return EpochKeyring(state, current_epoch, None, current, None)
    if state.phase == "prepared":
        if current_epoch == state.active and previous_epoch is None:
            return EpochKeyring(state, current_epoch, None, current, None)
        if current_epoch == state.other and previous_epoch == state.active:
            return EpochKeyring(state, current_epoch, previous_epoch, current, previous)
        raise _mismatch()
    if current_epoch != state.active:
        raise _mismatch()
    if state.phase == "rewrapping" and previous_epoch != state.other:
        raise _mismatch()
    if previous_epoch is not None and previous_epoch != state.other:
        raise _mismatch()
    return EpochKeyring(state, current_epoch, previous_epoch, current, previous)
