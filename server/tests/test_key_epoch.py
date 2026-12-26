"""Synthetic actual AES canaries, explicit phase selection; no database writes."""

import base64
import secrets
from dataclasses import replace

import pytest

from datafoundation.config import Secret
from datafoundation.store.key_epoch import EpochCanary, EpochState, canary_name, resolve_keyring
from datafoundation.store.sealing import (
    CANARY_PLAINTEXT,
    DecryptError,
    MasterKeyMismatch,
    platform_aad,
    seal,
)

AAD = b"synthetic envelope identity"


def key() -> Secret:
    return Secret(base64.b64encode(secrets.token_bytes(32)).decode("ascii"))


def canary(secret: Secret, epoch: int) -> EpochCanary:
    return EpochCanary(
        epoch, 1, seal(secret, CANARY_PLAINTEXT, platform_aad(canary_name(epoch), 1), epoch)
    )


def test_prepared_keeps_old_current_writable_new_node_read_only() -> None:
    a, b = key(), key()
    rows = {1: canary(a, 1), 2: canary(b, 2)}
    state = EpochState("prepared", 1, 2, 2)
    legacy = resolve_keyring(state, rows, a)
    assert legacy.writable
    value = legacy.seal_active(b"synthetic payload", AAD)
    assert value.kek_id == 1
    future = resolve_keyring(state, rows, b, a)
    assert not future.writable and future.open(value, AAD) == b"synthetic payload"
    with pytest.raises(MasterKeyMismatch):
        future.seal_active(b"synthetic payload", AAD)
    with pytest.raises(MasterKeyMismatch):
        future.open(seal(b, b"candidate cannot be business yet", AAD, 2), AAD)
    with pytest.raises(MasterKeyMismatch):
        resolve_keyring(state, rows, a, b)
    with pytest.raises(MasterKeyMismatch):
        resolve_keyring(state, rows, b)


def test_rewrap_only_old_declared_epoch_and_preserve_payload_bytes() -> None:
    a, b = key(), key()
    state = EpochState("rewrapping", 2, 1, 3)
    rows = {1: canary(a, 1), 2: canary(b, 2)}
    ring = resolve_keyring(state, rows, b, a)
    old = seal(a, b"same synthetic payload", AAD, 1)
    new = ring.rewrap_to_active(old, AAD)
    assert new.kek_id == 2 and ring.open(old, AAD) == ring.open(new, AAD)
    assert (new.nonce, new.ciphertext) == (old.nonce, old.ciphertext)
    assert new.wrapped_dek != old.wrapped_dek
    assert ring.seal_active(b"another", AAD).kek_id == 2
    with pytest.raises(MasterKeyMismatch):
        ring.rewrap_to_active(new, AAD)
    with pytest.raises(DecryptError):
        ring.rewrap_to_active(old, b"wrong synthetic aad")
    for config in [(a, b), (b, None)]:
        with pytest.raises(MasterKeyMismatch):
            resolve_keyring(state, rows, *config)
    # Matching the other key on a legacy declared epoch is not a valid fallback.
    with pytest.raises(DecryptError):
        ring.open(seal(b, b"wrong declared epoch", AAD, 1), AAD)


def test_verified_state_no_live_old_reads_removal_not_performed() -> None:
    a, b = key(), key()
    rows = {1: canary(a, 1), 2: canary(b, 2)}
    state = EpochState("verified", 2, 1, 4)
    ring = resolve_keyring(state, rows, b)
    assert ring.writable and ring.seal_active(b"synthetic", AAD).kek_id == 2
    with pytest.raises(MasterKeyMismatch):
        ring.open(seal(a, b"legacy", AAD, 1), AAD)
    with pytest.raises(MasterKeyMismatch):
        ring.rewrap_to_active(seal(a, b"legacy", AAD, 1), AAD)
    assert resolve_keyring(EpochState("stable", 2, None, 5), {2: rows[2]}, b, a).previous is None


def test_unknown_epoch_wrong_canary_and_same_key_epochs_refused() -> None:
    a, b = key(), key()
    state = EpochState("prepared", 1, 2, 2)
    rows = {1: canary(a, 1), 2: canary(b, 2)}
    with pytest.raises(MasterKeyMismatch):
        resolve_keyring(state, {1: rows[1]}, a)
    with pytest.raises(MasterKeyMismatch):
        resolve_keyring(state, {1: rows[1], 2: canary(a, 2)}, a)
    with pytest.raises(MasterKeyMismatch):
        resolve_keyring(state, rows, a, a)
    with pytest.raises(MasterKeyMismatch):
        resolve_keyring(state, rows, key())
    tampered = replace(rows[1].sealed, ciphertext=b"x" * len(rows[1].sealed.ciphertext))
    with pytest.raises(MasterKeyMismatch):
        resolve_keyring(state, {1: EpochCanary(1, 1, tampered), 2: rows[2]}, a)
    with pytest.raises(MasterKeyMismatch):
        resolve_keyring(state, {1: rows[1], 2: rows[1]}, a)


@pytest.mark.parametrize(
    ("phase", "active", "other"),
    [
        ("stable", 1, 2),
        ("prepared", 1, 3),
        ("rewrapping", 2, 2),
        ("verified", 3, 1),
        ("prepared", True, 2),
        ("stable", 0, None),
        ("stable", 1, None),
    ],
)
def test_state_invariants(phase: str, active: int, other: int | None) -> None:
    from typing import cast

    from datafoundation.store.key_epoch import EpochPhase

    # Invalid generation also covers otherwise well-shaped last case.
    with pytest.raises(MasterKeyMismatch):
        EpochState(
            cast(EpochPhase, phase),
            active,
            other,
            0 if phase == "stable" and active == 1 and other is None else 1,
        )
