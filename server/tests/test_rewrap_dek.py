"""Envelope rotation precursor: cryptography AEAD with synthetic random keys only."""

from __future__ import annotations

from dataclasses import replace

import pytest

from datafoundation.config import Secret
from datafoundation.store.sealing import DecryptError, rewrap_dek, seal, unseal
from tests.support.env import random_key


@pytest.mark.security
def test_rewrap_changes_only_outer_authentic_dek_envelope() -> None:
    old, new = Secret(random_key()), Secret(random_key())
    aad = b"synthetic|row|generation"
    payload = b"synthetic credential value"
    original = seal(old, payload, aad, kek_id=7)
    updated = rewrap_dek(old, new, original, aad, 8)
    assert updated.kek_id == 8
    assert updated.nonce == original.nonce and updated.ciphertext == original.ciphertext
    assert len(updated.dek_nonce) == 12 and updated.wrapped_dek != original.wrapped_dek
    assert unseal(new, updated, aad) == payload and unseal(old, original, aad) == payload
    with pytest.raises(DecryptError):
        unseal(old, updated, aad)
    with pytest.raises(DecryptError):
        unseal(new, updated, b"other")
    for rejected in (
        (new, original, aad),
        (old, original, b"other"),
        (old, replace(original, wrapped_dek=bytes(48)), aad),
    ):
        with pytest.raises(DecryptError):
            rewrap_dek(rejected[0], new if rejected[0] != new else old, rejected[1], rejected[2], 8)
    for epoch in (6, 7, 9, True, 2**31):
        with pytest.raises(ValueError, match="invalid rewrap transition"):
            rewrap_dek(old, new, original, aad, epoch)
    with pytest.raises(ValueError, match="invalid rewrap transition"):
        rewrap_dek(old, old, original, aad, 8)
