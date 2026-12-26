"""Actual epoch-selected pairing, admin rotation and stale cached auth on PG."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from datafoundation.bridge.client import ZensClient
from datafoundation.bridge.paired_sso import load_paired_sso
from datafoundation.bridge.pairing import PairingError, pair_once
from datafoundation.bridge.pairing_admin import PairAdminError, reset_pairing, rotate_pairing_secret
from datafoundation.bridge.paths import Endpoint
from datafoundation.config import Role, Secret, load_settings
from datafoundation.startup import check_master_key
from datafoundation.store import Database
from datafoundation.store.key_epoch import canary_name
from datafoundation.store.key_epoch_db import open_for_read
from datafoundation.store.sealing import CANARY_PLAINTEXT, Sealed, platform_aad, seal
from tests.bridge.test_pairing_org import pair_result
from tests.live.store.test_key_epoch_db_live import _transition
from tests.support.env import base_env, random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db

pytestmark = [pytest.mark.live, pytest.mark.security]


async def _prepare(meta: MetaDb, old: Secret, new: Secret) -> None:
    for epoch, key in ((1, old), (2, new)):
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
    await _transition(meta, "stable", 1, None, 2)
    await _transition(meta, "prepared", 1, 2, 3)


async def _credential(db: Database) -> tuple[int, Sealed]:
    async with db.platform() as tx:
        row = await tx.fetchrow(
            """SELECT version,kek_id,wrapped_dek,dek_nonce,nonce,ciphertext
               FROM df.platform_secrets WHERE name='zens_client_secret'"""
        )
        assert row is not None
        return row["version"], Sealed(
            row["kek_id"], row["wrapped_dek"], row["dek_nonce"], row["nonce"], row["ciphertext"]
        )


def test_actual_epoch_pairing_rotation_and_cached_old_node_fence(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        old, new = Secret(random_key()), Secret(random_key())
        env = base_env(DF_MASTER_KEY=old.reveal(), DF_PAIRING_CODE="zp1_" + "a" * 32)
        old_settings = load_settings(env, Role.SERVER)
        new_settings = load_settings(
            env | {"DF_MASTER_KEY": new.reveal(), "DF_MASTER_KEY_PREVIOUS": old.reveal()},
            Role.SERVER,
        )
        await check_master_key(db, old_settings)
        first = pair_result()
        first["client_secret"] = "zcs_" + secrets.token_urlsafe(32)
        client = ZensClient(
            old_settings.zens_url,
            transport=httpx.MockTransport(lambda _: httpx.Response(201, json=first)),
        )
        try:
            assert await pair_once(db, old_settings, client)
        finally:
            await client.aclose()
        initial = await _credential(db)
        assert initial[0] == 1 and initial[1].kek_id == 1

        cached = await load_paired_sso(db, old_settings)
        assert cached is not None
        try:
            await _prepare(migrated_db, old, new)
            assert await cached.protocol.pairing_current()
            calls = 0
            rotated = "zcs_" + secrets.token_urlsafe(32)
            expiry = datetime.now(UTC) + timedelta(minutes=30)

            async def activate(request: httpx.Request) -> httpx.Response:
                nonlocal calls
                calls += 1
                assert request.url.path == Endpoint.ROTATE_CREDENTIAL.value
                await _transition(migrated_db, "rewrapping", 2, 1, 4)
                return httpx.Response(
                    200, json={"client_secret": rotated, "previous_valid_until": expiry.isoformat()}
                )

            # New server with candidate/previous keys cannot perform a remote
            # destructive rotation before the DB activation.
            with pytest.raises(PairAdminError, match="master_key_mismatch"):
                await rotate_pairing_secret(
                    db, new_settings, transport=httpx.MockTransport(activate)
                )
            assert calls == 0
            # Actual owner transition commits inside the old node's network
            # callback: no epoch lock was carried across HTTP. Persist fails
            # closed after the remote rotation could have succeeded.
            with pytest.raises(PairAdminError, match="rotation_remote_may_have_succeeded"):
                await rotate_pairing_secret(
                    db, old_settings, transport=httpx.MockTransport(activate)
                )
            assert calls == 1 and await _credential(db) == initial
            assert not await cached.protocol.pairing_current()
            await check_master_key(db, new_settings)  # real registry, not old platform canary

            def current(request: httpx.Request) -> httpx.Response:
                nonlocal calls
                calls += 1
                assert request.url.path == Endpoint.ROTATE_CREDENTIAL.value
                return httpx.Response(
                    200, json={"client_secret": rotated, "previous_valid_until": expiry.isoformat()}
                )

            # New active node reads the validated old epoch (previous) then
            # writes only with its current epoch2 in the actual transaction.
            assert (
                await rotate_pairing_secret(
                    db, new_settings, transport=httpx.MockTransport(current)
                )
                == expiry
            )
            assert calls == 2
            version, encrypted = await _credential(db)
            assert version == 2 and encrypted.kek_id == 2
            async with db.platform() as tx:
                actual = await open_for_read(
                    tx, new, encrypted, platform_aad("zens_client_secret", version), previous=old
                )
            if actual != rotated.encode():
                raise AssertionError("synthetic rotated credential mismatch")
            reset = await reset_pairing(db, new_settings)
            assert reset.changed
            tombstone_version, tombstone = await _credential(db)
            assert tombstone_version == 3 and tombstone.kek_id == 2
            assert await load_paired_sso(db, new_settings) is None
        finally:
            await cached.aclose()

    run(with_db(migrated_db, body))


def test_actual_pair_exchange_activation_race_never_persists_old_epoch(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        old, new = Secret(random_key()), Secret(random_key())
        env = base_env(DF_MASTER_KEY=old.reveal(), DF_PAIRING_CODE="zp1_" + "a" * 32)
        old_settings = load_settings(env, Role.SERVER)
        await check_master_key(db, old_settings)
        await _prepare(migrated_db, old, new)
        new_settings = load_settings(
            env
            | {
                "DF_MASTER_KEY": new.reveal(),
                "DF_MASTER_KEY_PREVIOUS": old.reveal(),
                "DF_PAIRING_CODE": "zp1_" + "b" * 32,
            },
            Role.SERVER,
        )
        calls = 0
        result = pair_result()

        async def race(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            assert request.url.path == Endpoint.PAIR.value
            await _transition(migrated_db, "rewrapping", 2, 1, 4)
            return httpx.Response(201, json=result)

        stale_client = ZensClient(old_settings.zens_url, transport=httpx.MockTransport(race))
        try:
            with pytest.raises(PairingError, match="master_key_mismatch"):
                await pair_once(db, new_settings, stale_client)
            assert calls == 0
            with pytest.raises(PairingError, match="pairing_remote_may_have_succeeded"):
                await pair_once(db, old_settings, stale_client)
            assert calls == 1
            async with db.platform() as tx:
                assert await tx.fetchval("SELECT count(*) FROM df.zens_link") == 0
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.platform_secrets WHERE name='zens_client_secret'"
                    )
                    == 0
                )
        finally:
            await stale_client.aclose()
        # Explicit replacement code with new active settings, not automatic
        # retry of the consumed one-time old code.
        active_client = ZensClient(
            new_settings.zens_url,
            transport=httpx.MockTransport(lambda _: httpx.Response(201, json=result)),
        )
        try:
            assert await pair_once(db, new_settings, active_client)
            assert (await _credential(db))[1].kek_id == 2
        finally:
            await active_client.aclose()

    run(with_db(migrated_db, body))
