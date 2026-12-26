"""Prospective real synthetic PG proof; no production startup or rotation wiring."""

from __future__ import annotations

import secrets

import httpx
import pytest

from datafoundation.bridge.client import ZensClient
from datafoundation.bridge.paired_sso import load_paired_sso
from datafoundation.bridge.pairing import pair_once
from datafoundation.bridge.pairing_admin import reset_pairing
from datafoundation.bridge.paths import Endpoint
from datafoundation.bridge.platform_rewrap_reserved import rewrap_platform_reserved
from datafoundation.config import Role, Secret, Settings, load_settings
from datafoundation.startup import check_master_key
from datafoundation.store import Database, Row
from datafoundation.store.key_epoch_db import open_for_read
from datafoundation.store.sealing import Sealed, platform_aad, seal
from datafoundation.store.tenant_secret_rewrap_reserved import RewrapRefused
from tests.bridge.test_pairing_org import pair_result
from tests.live.bridge.test_epoch_pairing_live import _prepare
from tests.live.store.test_key_epoch_db_live import _transition
from tests.support.env import base_env, random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db

pytestmark = [pytest.mark.live, pytest.mark.security]
_WRAP = frozenset({"kek_id", "wrapped_dek", "dek_nonce"})


def _same(before: Row, after: Row, allowed: frozenset[str] = frozenset()) -> None:
    if set(before.keys()) != set(after.keys()) or any(
        before[k] != after[k] for k in before.keys() if k not in allowed
    ):
        raise AssertionError("unexpected platform stamp mutation")


async def _snapshot(db: Database) -> tuple[Row, Row, Row]:
    async with db.platform() as tx:
        key = await tx.fetchrow("SELECT * FROM df.platform_secrets WHERE name='zens_client_secret'")
        link = await tx.fetchrow("SELECT * FROM df.zens_link WHERE id=1")
        legacy = await tx.fetchrow(
            "SELECT * FROM df.platform_secrets WHERE name='master_key_canary'"
        )
        assert key is not None and link is not None and legacy is not None
        return key, link, legacy


async def _setup(db: Database) -> tuple[Settings, Settings, str, int]:
    old, new = Secret(random_key()), Secret(random_key())
    env = base_env(DF_MASTER_KEY=old.reveal(), DF_PAIRING_CODE="zp1_" + "a" * 32)
    old_settings = load_settings(env, Role.SERVER)
    new_settings = load_settings(
        env | {"DF_MASTER_KEY": new.reveal(), "DF_MASTER_KEY_PREVIOUS": old.reveal()},
        Role.SERVER,
    )
    await check_master_key(db, old_settings)
    body = pair_result()
    credential = "zcs_" + secrets.token_urlsafe(32)
    body["client_secret"] = credential
    calls = 0

    def pair_response(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.url.path == Endpoint.PAIR.value
        return httpx.Response(201, json=body)

    client = ZensClient(old_settings.zens_url, transport=httpx.MockTransport(pair_response))
    try:
        assert await pair_once(db, old_settings, client)
    finally:
        await client.aclose()
    return old_settings, new_settings, credential, calls


async def _activate(meta: MetaDb, old: Settings, new: Settings) -> None:
    await _prepare(meta, old.master_key, new.master_key)
    await _transition(meta, "rewrapping", 2, 1, 4)


def test_real_platform_rewrap_pair_stamps_and_advisory_refusal(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        old, new, credential, pair_calls = await _setup(db)
        assert pair_calls == 1
        before = await _snapshot(db)
        assert before[0]["kek_id"] == 1
        stale = await load_paired_sso(db, old)
        assert stale is not None
        try:
            with pytest.raises(RewrapRefused):
                await rewrap_platform_reserved(db, new)
            await _prepare(migrated_db, old.master_key, new.master_key)
            with pytest.raises(RewrapRefused):
                await rewrap_platform_reserved(db, new)
            await _transition(migrated_db, "rewrapping", 2, 1, 4)
            assert not await stale.protocol.pairing_current()
            active = await load_paired_sso(db, new)
            assert active is not None and active.auth is not None
            try:
                scope = frozenset({"agent.tools"})
                assert await active.protocol.pairing_current()
                assert await active.auth.current_scopes(scope)
                # Real separate pool transaction owns the exact existing pairing lock.
                async with db.platform() as tx:
                    await tx.execute("SELECT pg_advisory_xact_lock(df.advisory_key('df_pairing'))")
                    with pytest.raises(RewrapRefused):
                        await rewrap_platform_reserved(db, new)
                for first, last in zip(before, await _snapshot(db), strict=True):
                    _same(first, last)
                async with db.platform() as tx:
                    await tx.execute("UPDATE df.zens_link SET state='disabled' WHERE id=1")
                with pytest.raises(RewrapRefused):
                    await rewrap_platform_reserved(db, new)
                async with db.platform() as tx:
                    await tx.execute("UPDATE df.zens_link SET state='paired' WHERE id=1")
                for first, last in zip(before, await _snapshot(db), strict=True):
                    _same(first, last)
                assert await rewrap_platform_reserved(db, new) == "rewrapped"
                after = await _snapshot(db)
                _same(before[0], after[0], _WRAP)
                _same(before[1], after[1])
                _same(before[2], after[2])
                assert after[0]["kek_id"] == 2
                assert await active.protocol.pairing_current()
                assert await active.auth.current_scopes(scope)
                assert not await stale.protocol.pairing_current()
                assert await rewrap_platform_reserved(db, new) == "already_current"
                for first, last in zip(after, await _snapshot(db), strict=True):
                    _same(first, last)
                value = Sealed(
                    after[0]["kek_id"],
                    after[0]["wrapped_dek"],
                    after[0]["dek_nonce"],
                    after[0]["nonce"],
                    after[0]["ciphertext"],
                )
                async with db.platform() as tx:
                    opened = await open_for_read(
                        tx,
                        new.master_key,
                        value,
                        platform_aad("zens_client_secret", after[0]["version"]),
                        previous=old.master_key,
                    )
                if opened != credential.encode():
                    raise AssertionError("synthetic client credential mismatch")
                # Revoking an actual scope remains immediately effective;
                # the earlier maintenance operation never updated pair stamps.
                async with db.platform() as tx:
                    await tx.execute(
                        "UPDATE df.zens_link SET scopes_allowed=ARRAY['openid'] WHERE id=1"
                    )
                assert not await active.auth.current_scopes(scope)
            finally:
                await active.aclose()
        finally:
            await stale.aclose()

    run(with_db(migrated_db, body))


def test_real_platform_wrong_aad_refused(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        old, new, _, _ = await _setup(db)
        before = await _snapshot(db)
        # Synthetic legacy corruption deliberately sealed under a different AAD.
        # The product helper must not guess a binding or reopen plaintext.
        bad = seal(old.master_key, b"synthetic-local", b"wrong", 1)
        async with db.platform() as tx:
            await tx.execute(
                """UPDATE df.platform_secrets SET wrapped_dek=$1,dek_nonce=$2,
                     nonce=$3,ciphertext=$4 WHERE name='zens_client_secret'""",
                bad.wrapped_dek,
                bad.dek_nonce,
                bad.nonce,
                bad.ciphertext,
            )
        damaged = await _snapshot(db)
        _same(before[1], damaged[1])
        _same(before[2], damaged[2])
        await _activate(migrated_db, old, new)
        with pytest.raises(RewrapRefused):
            await rewrap_platform_reserved(db, new)
        for first, last in zip(damaged, await _snapshot(db), strict=True):
            _same(first, last)

    run(with_db(migrated_db, body))


def test_real_platform_legacy_tombstone_refused(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        old, new, _, _ = await _setup(db)
        # Actual reset creates a legacy tombstone, not a new epoch or DELETE.
        assert (await reset_pairing(db, old)).changed
        tombstone = await _snapshot(db)
        assert tombstone[0]["kek_id"] == 1 and tombstone[1]["state"] == "unpaired"
        await _activate(migrated_db, old, new)
        with pytest.raises(RewrapRefused):
            await rewrap_platform_reserved(db, new)
        for first, last in zip(tombstone, await _snapshot(db), strict=True):
            _same(first, last)

    run(with_db(migrated_db, body))
