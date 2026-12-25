"""Actual DB resolver and both 0018 owner/writer lock race orderings."""

from __future__ import annotations

import asyncio
from typing import Any

import asyncpg
import pytest

from datafoundation.config import Secret
from datafoundation.connect.credentials import credential_aad
from datafoundation.connect.master_sync.material import _aad
from datafoundation.store import Database, Tx
from datafoundation.store.errors import CheckViolation, InsufficientPrivilege
from datafoundation.store.key_epoch import canary_name
from datafoundation.store.key_epoch_db import (
    LegacyKeyring,
    load_db_keyring,
    open_for_read,
    seal_for_write,
)
from datafoundation.store.sealing import (
    CANARY_PLAINTEXT,
    MasterKeyMismatch,
    Sealed,
    ensure_master_key_canary,
    platform_aad,
    seal,
)
from tests.live.store.test_key_epoch_fence import Seed, _seed, _untouched
from tests.support.env import random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db

pytestmark = [pytest.mark.live, pytest.mark.security]


async def _canaries(meta: MetaDb, seed: Seed) -> None:
    for epoch, key in ((1, seed.old), (2, seed.new)):
        value = seal(key, CANARY_PLAINTEXT, platform_aad(canary_name(epoch), 1), epoch)
        await meta.owner_fetch(
            """INSERT INTO df.key_epoch_canaries
               (kek_id,version,wrapped_dek,dek_nonce,nonce,ciphertext)
               VALUES($1,1,$2,$3,$4,$5) RETURNING kek_id""",
            epoch,
            value.wrapped_dek,
            value.dek_nonce,
            value.nonce,
            value.ciphertext,
        )


async def _transition(
    meta: MetaDb, phase: str, active: int, other: int | None, generation: int
) -> None:
    rows = await meta.owner_fetch(
        """UPDATE df.key_epoch_state SET phase=$1,active_kek_id=$2,other_kek_id=$3,generation=$4
           WHERE generation=$4-1 RETURNING generation""",
        phase,
        active,
        other,
        generation,
    )
    assert len(rows) == 1


async def _replace_tenant(tx: Tx, seed: Seed, value: Sealed) -> None:
    assert (
        await tx.execute(
            """UPDATE df.sealed_secrets SET kek_id=$2,wrapped_dek=$3,
                dek_nonce=$4,nonce=$5,ciphertext=$6
           WHERE owner_id=$1""",
            seed.source,
            value.kek_id,
            value.wrapped_dek,
            value.dek_nonce,
            value.nonce,
            value.ciphertext,
        )
        == "UPDATE 1"
    )


async def _tenant_row(tx: Tx, seed: Seed) -> Sealed:
    row = await tx.fetchrow(
        """SELECT kek_id,wrapped_dek,dek_nonce,nonce,ciphertext
           FROM df.sealed_secrets WHERE owner_id=$1""",
        seed.source,
    )
    assert row is not None
    return Sealed(
        row["kek_id"], row["wrapped_dek"], row["dek_nonce"], row["nonce"], row["ciphertext"]
    )


def test_legacy_no_canary_does_not_initialize_actual_db(migrated_db: MetaDb) -> None:
    master, other = Secret(random_key()), Secret(random_key())

    async def body(db: Database) -> None:
        initial = await _untouched(migrated_db)
        async with db.platform() as tx:
            ring = await load_db_keyring(tx, master)
            assert isinstance(ring, LegacyKeyring)
            assert not ring.canary_verified and not ring.writable and not ring.rotation_verified
            assert await tx.fetchval("SELECT count(*) FROM df.platform_secrets") == 0
        with pytest.raises(MasterKeyMismatch):
            async with db.platform() as tx:
                await seal_for_write(tx, master, b"no canary", b"aad")
        assert await _untouched(migrated_db) == initial
        # Exactly the pre-existing startup bootstrap; loader itself did not write.
        async with db.platform() as tx:
            assert await ensure_master_key_canary(tx, master)
            ring = await load_db_keyring(tx, master, for_write=True)
            assert isinstance(ring, LegacyKeyring) and ring.canary_verified and ring.writable
        snapshot = await _untouched(migrated_db)
        async with db.platform() as tx:
            ring = await load_db_keyring(tx, other, master)
            assert isinstance(ring, LegacyKeyring) and ring.canary_verified and not ring.writable
            assert not ring.rotation_verified
            assert (
                await tx.fetchval("SELECT phase FROM df.key_epoch_state WHERE singleton=true")
                == "legacy_unverified"
            )
            assert await tx.fetchval("SELECT count(*) FROM df.key_epoch_canaries") == 0
        assert await _untouched(migrated_db) == snapshot

    run(with_db(migrated_db, body))


def test_owner_first_rejects_stale_seal_and_new_epoch_all_stores(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        seed = await _seed(db)
        await _canaries(migrated_db, seed)
        await _transition(migrated_db, "stable", 1, None, 2)
        aad = credential_aad(seed.a, seed.source, 1)
        # Same-active generation change is not locked by the loader: it is
        # safe because the actual immutable active canary/epoch is unchanged.
        async with db.in_tenant(seed.a) as tx:
            value = await seal_for_write(tx, seed.old, b"before prepare", aad)
            await _transition(migrated_db, "prepared", 1, 2, 3)
            await _replace_tenant(tx, seed, value)
        before = await _untouched(migrated_db)
        # Owner commits new epoch after the read/crypto but before actual SQL.
        with pytest.raises(CheckViolation):
            async with db.in_tenant(seed.a) as tx:
                stale = await seal_for_write(tx, seed.old, b"stale writer", aad)
                await _transition(migrated_db, "rewrapping", 2, 1, 4)
                await _replace_tenant(tx, seed, stale)
        assert await _untouched(migrated_db) == before
        async with db.in_tenant(seed.a) as tx:
            stored = await _tenant_row(tx, seed)
            assert (
                stored.kek_id == 1
                and await open_for_read(tx, seed.new, stored, aad, previous=seed.old)
                == b"before prepare"
            )
            current = await seal_for_write(tx, seed.new, b"current", aad, previous=seed.old)
            await _replace_tenant(tx, seed, current)
            assert current.kek_id == 2
        async with db.platform() as tx:
            platform = await seal_for_write(
                tx,
                seed.new,
                b"new pairing",
                platform_aad("zens_client_secret", 1),
                previous=seed.old,
            )
            assert (
                await tx.execute(
                    """UPDATE df.platform_secrets SET kek_id=$1,wrapped_dek=$2,
                        dek_nonce=$3,nonce=$4,ciphertext=$5
                   WHERE name='zens_client_secret'""",
                    platform.kek_id,
                    platform.wrapped_dek,
                    platform.dek_nonce,
                    platform.nonce,
                    platform.ciphertext,
                )
                == "UPDATE 1"
            )
        async with db.in_tenant(seed.b) as tx:
            material = await seal_for_write(
                tx, seed.new, b"new identity", _aad(seed.binding), previous=seed.old
            )
            assert (
                await tx.execute(
                    """UPDATE df.master_sync_state SET identity_material_kek_id=$1,
                     identity_material_wrapped_dek=$2,identity_material_dek_nonce=$3,
                     identity_material_nonce=$4,identity_material_ciphertext=$5
                   WHERE master_sync_id=$6""",
                    material.kek_id,
                    material.wrapped_dek,
                    material.dek_nonce,
                    material.nonce,
                    material.ciphertext,
                    seed.binding.mapping_id,
                )
                == "UPDATE 1"
            )
        assert platform.kek_id == material.kek_id == 2
        with pytest.raises(InsufficientPrivilege):
            async with db.platform() as tx:
                await tx.execute("UPDATE df.key_epoch_state SET generation=generation+1")
        with pytest.raises(MasterKeyMismatch):
            async with db.platform() as tx:
                await seal_for_write(tx, seed.old, b"stale", b"aad")

    run(with_db(migrated_db, body))


def test_writer_first_0018_trigger_blocks_owner_until_actual_commit(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        seed = await _seed(db)
        await _canaries(migrated_db, seed)
        await _transition(migrated_db, "stable", 1, None, 2)
        await _transition(migrated_db, "prepared", 1, 2, 3)
        owner = await asyncpg.connect(migrated_db.owner_dsn)
        task: asyncio.Task[Any] | None = None
        aad = credential_aad(seed.a, seed.source, 1)
        try:
            async with db.in_tenant(seed.a) as tx:
                value = await seal_for_write(tx, seed.old, b"committed before activation", aad)
                await _replace_tenant(tx, seed, value)
                writer_pid = await tx.fetchval("SELECT pg_backend_pid()")
                task = asyncio.create_task(
                    owner.fetchval(
                        """UPDATE df.key_epoch_state SET phase='rewrapping',active_kek_id=2,
                         other_kek_id=1,generation=4 WHERE generation=3 RETURNING generation"""
                    )
                )
                control = await asyncpg.connect(migrated_db.super_dsn)
                try:
                    for _ in range(100):
                        blockers = await control.fetchval(
                            "SELECT pg_blocking_pids($1)", owner.get_server_pid()
                        )
                        if writer_pid in blockers:
                            break
                        await asyncio.sleep(0.01)
                    assert writer_pid in blockers and not task.done()
                finally:
                    await control.close()
            assert task is not None and await asyncio.wait_for(task, timeout=5) == 4
            async with db.in_tenant(seed.a) as tx:
                stored = await _tenant_row(tx, seed)
                assert stored.kek_id == 1
                assert (
                    await open_for_read(tx, seed.new, stored, aad, previous=seed.old)
                    == b"committed before activation"
                )
                assert (
                    await tx.fetchval("SELECT phase FROM df.key_epoch_state WHERE singleton=true")
                    == "rewrapping"
                )
        finally:
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            await owner.close()

    run(with_db(migrated_db, body))
