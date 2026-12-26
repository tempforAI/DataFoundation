"""Independent real PG pools, sealed pairing, fresh signed SA, no worker pairing."""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx
import pytest

from datafoundation.bridge import pairing
from datafoundation.bridge.client import BridgeError, ZensClient
from datafoundation.bridge.manifest import manifest
from datafoundation.bridge.pairing import pair_once, parse_pair_result
from datafoundation.bridge.paths import Endpoint
from datafoundation.bridge.worker_target import worker_target
from datafoundation.config import Role, Secret, Settings, load_settings
from datafoundation.startup import check_master_key
from datafoundation.store import Database, Tx, migrate
from datafoundation.store.sealing import CANARY_NAME, CANARY_PLAINTEXT, Sealed, platform_aad, seal
from datafoundation.tenancy.provision import provision_tenant
from tests.bridge.test_pairing_org import pair_result
from tests.bridge.test_sso_flow import Setup, b64
from tests.live.connect.test_source_epoch_live import _prepared
from tests.live.store.test_key_epoch_db_live import _transition
from tests.support.env import base_env, random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db

_KID = "zk_20261224_12345678"


async def _seed_historical_0011_pair(
    db: Database,
    settings: Settings,
    client: ZensClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Persist the historical 0011 envelope shape before the real migration.

    The new runtime does not attempt to load a keyring when 0018 is missing.
    This fixture deliberately uses the old actual epoch1 sealing primitive and
    original pairing SQL persistence, not a missing-table product fallback.
    """
    document = manifest(settings)
    code = settings.pairing_code
    assert isinstance(code, Secret)
    body = await client.request(
        Endpoint.PAIR, body={"pairing_code": code.reveal(), "manifest": document}
    )
    result = parse_pair_result(body)

    async def old_seal(
        tx: Tx, current: Secret, plaintext: bytes, aad: bytes, *, previous: Secret | None = None
    ) -> Sealed:
        return seal(current, plaintext, aad, 1)

    async with db.platform() as tx:
        canary = seal(settings.master_key, CANARY_PLAINTEXT, platform_aad(CANARY_NAME, 1), 1)
        await tx.execute(
            """INSERT INTO df.platform_secrets
               (name,version,kek_id,wrapped_dek,dek_nonce,nonce,ciphertext)
               VALUES($1,1,1,$2,$3,$4,$5)""",
            CANARY_NAME,
            canary.wrapped_dek,
            canary.dek_nonce,
            canary.nonce,
            canary.ciphertext,
        )
        with monkeypatch.context() as historical:
            historical.setattr(pairing, "seal_for_write", old_seal)
            await pairing._persist(tx, settings, result, document)
    for tid, installation in result.installations:
        if installation.status == "active":
            await provision_tenant(db, tid, installation)


@pytest.mark.live
@pytest.mark.security
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("epoch_change", [False, True])
def test_independent_worker_current_sealed_pair_and_installation(
    ns_empty_db: MetaDb, legacy: bool, epoch_change: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    migrated_db = ns_empty_db
    files = migrate.load_migrations()
    legacy_files = [file for file in files if int(file.version[:4]) <= 11]
    assert len(legacy_files) == 11
    run(
        migrate.migrate(
            migrated_db.owner_secret, "0.1.0-worker-test", legacy_files if legacy else files
        )
    )

    async def body(server_db: Database) -> None:
        setup = Setup()
        setup.now = datetime.now(UTC)
        tenant = UUID(setup.tenant)
        scopes = ["ontology.read", "records.write"]
        calls: list[str] = []

        async def peer(req: httpx.Request) -> httpx.Response:
            assert req.url.host == "zens.test"
            path = req.url.path
            calls.append(path)
            if path == Endpoint.PAIR.value:
                paired = pair_result()
                paired["client_id"] = setup.client_id
                paired["client_secret"] = "zcs_" + secrets.token_urlsafe(32)
                paired["installations"] = [
                    {
                        "tenant_id": setup.tenant,
                        "installation_id": setup.install,
                        "service_account_id": setup.account,
                        "status": "active",
                        "key": "df",
                        "scopes": scopes,
                    }
                ]
                return httpx.Response(201, json=paired)
            if path == Endpoint.JWKS.value:
                return httpx.Response(
                    200,
                    json={
                        "keys": [
                            {
                                "alg": "EdDSA",
                                "kid": _KID,
                                "kty": "OKP",
                                "crv": "Ed25519",
                                "use": "sig",
                                "x": b64(setup.key.public_key().public_bytes_raw()),
                            }
                        ]
                    },
                )
            if path == Endpoint.OAUTH_EXCHANGE.value:
                assert json.loads(req.content)["tenant_id"] == setup.tenant
                claims = setup.base(600) | {
                    "ext": "df",
                    "sub": setup.account,
                    "aud": ["zens-api"],
                    "cid": setup.client_id,
                    "scope": " ".join(scopes),
                }
                head = b64(json.dumps({"alg": "EdDSA", "typ": "zens-sa+jwt", "kid": _KID}).encode())
                token = head + "." + b64(json.dumps(claims).encode())
                token += "." + b64(setup.key.sign(token.encode()))
                return httpx.Response(
                    200,
                    json={
                        "access_token": token,
                        "token_type": "Bearer",
                        "expires_in": 600,
                        "installation_id": setup.install,
                        "service_account_id": setup.account,
                    },
                )
            if path == Endpoint.ONTOLOGY.value:
                return httpx.Response(200, json={"seq": 1})
            assert path.endswith("/records/upsert")
            if epoch_change:
                await _transition(migrated_db, "rewrapping", 2, 1, 4)
            else:
                async with server_db.platform() as tx:
                    # Revocation during the outbound call comes from the independent
                    # server pool, not from the worker's cached authorization.
                    await tx.execute(
                        "UPDATE df.zens_link SET scopes_allowed="
                        "array_remove(scopes_allowed,'records.write') WHERE id=1"
                    )
            return httpx.Response(
                200,
                json={
                    "summary": {"created": 1, "updated": 0, "unchanged": 0, "failed": 0},
                    "results": [
                        {"index": 0, "status": "created", "id": str(uuid4()), "version": 1}
                    ],
                },
            )

        env = base_env(
            DF_PUBLIC_URL="https://df.test",
            DF_CALLBACK_URL="http://10.0.0.8:8700",
            DF_ZENS_URL="https://zens.test",
            DF_PAIRING_CODE="zp1_" + "a" * 32,
        )
        server_settings = load_settings(env, Role.SERVER)
        worker_settings = load_settings(env, Role.WORKER)
        bootstrap = ZensClient("https://zens.test", transport=httpx.MockTransport(peer))
        worker_db = await Database.open(
            migrated_db.app_secret, max_size=2, application_name="df-test-independent-worker"
        )
        try:
            if legacy:
                await _seed_historical_0011_pair(server_db, server_settings, bootstrap, monkeypatch)
            else:
                await check_master_key(server_db, server_settings)
                assert await pair_once(server_db, server_settings, bootstrap)
            before = len(calls)
            async with server_db.platform() as tx:
                keys_before = await tx.fetch("SELECT * FROM df.zens_jwks_keys ORDER BY kid")
                sealed_before = await tx.fetchrow(
                    "SELECT version,updated_at,ciphertext FROM df.platform_secrets "
                    "WHERE name='zens_client_secret'"
                )
            if legacy:
                # Durable old-schema pairing and exact historical migration
                # digests survive a forward migration. No reset or re-pair.
                upgrade = await migrate.migrate(
                    migrated_db.owner_secret, "0.1.0-worker-upgrade", files
                )
                assert upgrade.applied == tuple(file.version for file in files[11:])
                assert upgrade.current == tuple(file.version for file in files)
                assert not await migrate.verify(migrated_db.owner_secret, files)
                async with server_db.platform() as tx:
                    assert (
                        await tx.fetch("SELECT * FROM df.zens_jwks_keys ORDER BY kid")
                        == keys_before
                    )
                    assert (
                        await tx.fetchrow(
                            "SELECT version,updated_at,ciphertext FROM df.platform_secrets "
                            "WHERE name='zens_client_secret'"
                        )
                        == sealed_before
                    )
            next_settings = worker_settings
            if epoch_change:
                new_key = Secret(random_key())
                await _prepared(migrated_db, worker_settings.master_key, new_key)
                next_settings = load_settings(
                    env
                    | {
                        "DF_MASTER_KEY": new_key.reveal(),
                        "DF_MASTER_KEY_PREVIOUS": worker_settings.master_key.reveal(),
                    },
                    Role.WORKER,
                )
                with pytest.raises(BridgeError, match="permission_denied"):
                    async with worker_target(
                        worker_db, next_settings, tenant, transport=httpx.MockTransport(peer)
                    ):
                        pytest.fail("standby unexpectedly permitted a master write target")
                assert len(calls) == before
            # A separate worker pool cannot silently use the browser origin
            # instead of the explicitly paired callback, or an unrelated tenant.
            for cfg, other in (
                (load_settings(env | {"DF_CALLBACK_URL": ""}, Role.WORKER), tenant),
                (worker_settings, uuid4()),
            ):
                with pytest.raises(BridgeError):
                    async with worker_target(
                        worker_db, cfg, other, transport=httpx.MockTransport(peer)
                    ):
                        pytest.fail("unexpected target")
            assert len(calls) == before
            async with worker_target(
                worker_db, worker_settings, tenant, transport=httpx.MockTransport(peer)
            ) as target:
                assert len(calls) == before
                assert (await target.ontology())["seq"] == 1
                assert calls[before:] == [
                    Endpoint.OAUTH_EXCHANGE.value,
                    Endpoint.JWKS.value,
                    Endpoint.ONTOLOGY.value,
                ]
                async with server_db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.zens_installations SET synced_at=clock_timestamp()"
                        "-interval '16 minutes' WHERE tenant_id=$1",
                        tenant,
                    )
                with pytest.raises(BridgeError, match="permission_denied"):
                    await target.ontology()
                assert len(calls) == before + 3
                async with server_db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.zens_installations SET synced_at=clock_timestamp() "
                        "WHERE tenant_id=$1",
                        tenant,
                    )
                confirmed = await target.upsert("items", "$identity", ({"name": "a"},))
                assert confirmed["summary"]["created"] == 1
                with pytest.raises(BridgeError, match="master_write_authority_lost"):
                    await target.after_commit()
                assert len(calls) == before + 4
                with pytest.raises(BridgeError, match="permission_denied"):
                    await target.ontology()
            async with server_db.platform() as tx:
                if not epoch_change:
                    await tx.execute(
                        "UPDATE df.zens_link SET scopes_allowed="
                        "array_append(scopes_allowed,'records.write') WHERE id=1"
                    )
                assert await tx.fetch("SELECT * FROM df.zens_jwks_keys ORDER BY kid") == keys_before
                assert (
                    await tx.fetchrow(
                        "SELECT version,updated_at,ciphertext FROM df.platform_secrets "
                        "WHERE name='zens_client_secret'"
                    )
                    == sealed_before
                )
            # The exited context cannot be revived even when global scope returns.
            with pytest.raises(BridgeError, match="permission_denied"):
                await target.ontology()
            assert len(calls) == before + 4
            if epoch_change:
                with pytest.raises(BridgeError, match="permission_denied"):
                    async with worker_target(
                        worker_db, worker_settings, tenant, transport=httpx.MockTransport(peer)
                    ):
                        pytest.fail("old worker unexpectedly permitted after activation")
                assert len(calls) == before + 4
            async with worker_target(
                worker_db, next_settings, tenant, transport=httpx.MockTransport(peer)
            ) as another:
                assert (await another.ontology())["seq"] == 1
            assert calls[before + 4 :] == [
                Endpoint.OAUTH_EXCHANGE.value,
                Endpoint.JWKS.value,
                Endpoint.ONTOLOGY.value,
            ]
        finally:
            await worker_db.close()
            await bootstrap.aclose()
            await setup.client.aclose()

    run(with_db(migrated_db, body))
