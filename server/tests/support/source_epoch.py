"""Real synthetic canary material for source-lane pure and live fixtures."""

from __future__ import annotations

from typing import Any

from datafoundation.config import Secret
from datafoundation.store import Database
from datafoundation.store.key_epoch import (
    EpochCanary,
    EpochKeyring,
    EpochState,
    canary_name,
    resolve_keyring,
)
from datafoundation.store.sealing import (
    CANARY_PLAINTEXT,
    ensure_master_key_canary,
    platform_aad,
    seal,
)


def synthetic_ring(master: Secret) -> EpochKeyring:
    canary = EpochCanary(1, 1, seal(master, CANARY_PLAINTEXT, platform_aad(canary_name(1), 1), 1))
    return resolve_keyring(EpochState("stable", 1, None, 1), {1: canary}, master)


def legacy_epoch_rows(master: Secret) -> list[dict[str, Any]]:
    value = seal(master, CANARY_PLAINTEXT, platform_aad(canary_name(1), 1), 1)
    return [
        {
            "phase": "legacy_unverified",
            "active_kek_id": None,
            "other_kek_id": None,
            "generation": 1,
            "canary_epoch": 1,
            "canary_version": 1,
            "canary_wrapped_dek": value.wrapped_dek,
            "canary_dek_nonce": value.dek_nonce,
            "canary_nonce": value.nonce,
            "canary_ciphertext": value.ciphertext,
        }
    ]


async def initialize_source_epoch(db: Database, master: Secret) -> None:
    # Explicit test setup via the actual original startup helper; ordinary
    # product source reads/writes must never create this canary themselves.
    async with db.platform() as tx:
        await ensure_master_key_canary(tx, master)
