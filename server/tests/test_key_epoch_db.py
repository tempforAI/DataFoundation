"""Loader shape and actual cryptography; DB read spy never writes."""

from __future__ import annotations

from typing import cast

import pytest

from datafoundation.config import Secret
from datafoundation.store.db import Row, Tx
from datafoundation.store.key_epoch import canary_name
from datafoundation.store.key_epoch_db import (
    LegacyKeyring,
    load_db_keyring,
    open_for_read,
    seal_for_write,
)
from datafoundation.store.sealing import (
    CANARY_PLAINTEXT,
    DecryptError,
    MasterKeyMismatch,
    Sealed,
    platform_aad,
    seal,
)
from tests.support.env import random_key

pytestmark = [pytest.mark.asyncio, pytest.mark.security]


class ReadOnly:
    def __init__(self, rows: list[Row]) -> None:
        self.rows = rows
        self.calls = 0

    async def fetch(self, statement: str) -> list[Row]:
        self.calls += 1
        assert "df.key_epoch_state" in statement and "df.key_epoch_canaries" in statement
        assert "df.platform_secrets" in statement and "master_key_canary" in statement
        assert "FOR SHARE" not in statement and "UPDATE" not in statement
        assert "df.sealed_secrets" not in statement and "df.master_sync_state" not in statement
        return self.rows


def _key() -> Secret:
    return Secret(random_key())


def _row(
    phase: str,
    active: int | None,
    other: int | None,
    generation: int,
    value: Sealed | None,
) -> Row:
    return {
        "phase": phase,
        "active_kek_id": active,
        "other_kek_id": other,
        "generation": generation,
        "canary_epoch": value.kek_id if value else None,
        "canary_version": 1 if value else None,
        "canary_wrapped_dek": value.wrapped_dek if value else None,
        "canary_dek_nonce": value.dek_nonce if value else None,
        "canary_nonce": value.nonce if value else None,
        "canary_ciphertext": value.ciphertext if value else None,
    }


def _canary(secret: Secret, epoch: int) -> Sealed:
    return seal(secret, CANARY_PLAINTEXT, platform_aad(canary_name(epoch), 1), epoch)


async def test_legacy_observation_no_bootstrap_and_no_fallback() -> None:
    old, new = _key(), _key()
    fake = ReadOnly([_row("legacy_unverified", None, None, 1, None)])
    tx = cast(Tx, fake)
    ring = await load_db_keyring(tx, old)
    assert isinstance(ring, LegacyKeyring)
    assert not ring.canary_verified and not ring.rotation_verified and not ring.writable
    with pytest.raises(MasterKeyMismatch):
        await seal_for_write(tx, old, b"synthetic", b"aad")
    fake.rows = [_row("legacy_unverified", None, None, 1, _canary(old, 1))]
    ring = await load_db_keyring(tx, old, new, for_write=True)
    assert isinstance(ring, LegacyKeyring) and ring.canary_verified and ring.writable
    old_value = ring.seal_active(b"legacy", b"aad")
    assert old_value.kek_id == 1 and await open_for_read(tx, old, old_value, b"aad") == b"legacy"
    mixed = seal(new, b"mixed", b"aad", 1)
    with pytest.raises(DecryptError):
        await open_for_read(tx, old, mixed, b"aad", previous=new)
    standby = await load_db_keyring(tx, new, old)
    assert isinstance(standby, LegacyKeyring) and standby.canary_verified and not standby.writable
    assert standby.open(old_value, b"aad") == b"legacy"
    with pytest.raises(MasterKeyMismatch):
        await seal_for_write(tx, new, b"never use previous", b"aad", previous=old)
    wrong = await load_db_keyring(tx, _key())
    assert isinstance(wrong, LegacyKeyring) and not wrong.canary_verified
    assert fake.calls == 8


@pytest.mark.parametrize(
    "case", ["missing", "duplicate", "wrong_epoch", "wrong_generation", "bad_phase"]
)
async def test_invalid_registry_fixed_failure(case: str) -> None:
    old, new = _key(), _key()
    rows = [
        _row("prepared", 1, 2, 3, _canary(old, 1)),
        _row("prepared", 1, 2, 3, _canary(new, 2)),
    ]
    if case == "missing":
        rows.pop()
    elif case == "duplicate":
        rows[1] = rows[0]
    elif case == "wrong_epoch":
        rows[1] = _row("prepared", 1, 2, 3, _canary(new, 3))
    elif case == "wrong_generation":
        rows[1] = _row("prepared", 1, 2, 4, _canary(new, 2))
    else:
        rows = [_row("unknown", 1, None, 2, _canary(old, 1))]
    fake = ReadOnly(rows)
    with pytest.raises(MasterKeyMismatch, match="master_key_mismatch"):
        await load_db_keyring(cast(Tx, fake), old)
    assert fake.calls == 1


async def test_prepared_and_active_verified_canary_selection() -> None:
    old, new = _key(), _key()
    fake = ReadOnly(
        [_row("prepared", 1, 2, 3, _canary(old, 1)), _row("prepared", 1, 2, 3, _canary(new, 2))]
    )
    tx = cast(Tx, fake)
    old_value = await seal_for_write(tx, old, b"legacy", b"aad")
    assert old_value.kek_id == 1
    assert await open_for_read(tx, new, old_value, b"aad", previous=old) == b"legacy"
    with pytest.raises(MasterKeyMismatch):
        await seal_for_write(tx, new, b"standby", b"aad", previous=old)
    fake.rows = [
        _row("rewrapping", 2, 1, 4, _canary(old, 1)),
        _row("rewrapping", 2, 1, 4, _canary(new, 2)),
    ]
    new_value = await seal_for_write(tx, new, b"active", b"aad", previous=old)
    assert new_value.kek_id == 2
    assert await open_for_read(tx, new, old_value, b"aad", previous=old) == b"legacy"
    with pytest.raises(MasterKeyMismatch):
        await seal_for_write(tx, old, b"stale old process", b"aad")
    fake.rows = [
        _row("verified", 2, 1, 5, _canary(old, 1)),
        _row("verified", 2, 1, 5, _canary(new, 2)),
    ]
    with pytest.raises(MasterKeyMismatch):
        await open_for_read(tx, new, old_value, b"aad", previous=old)
    assert await open_for_read(tx, new, new_value, b"aad") == b"active"
