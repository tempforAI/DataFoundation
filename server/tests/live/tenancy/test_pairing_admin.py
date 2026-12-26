"""Real PG offline lifecycle: rotate exactly once and revoke local access without deleting data."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
import pytest

from datafoundation.bridge.client import BridgeError, ZensClient
from datafoundation.bridge.org_snapshot import parse_pages, publish_snapshot
from datafoundation.bridge.paired_sso import load_paired_sso
from datafoundation.bridge.pairing import pair_once
from datafoundation.bridge.pairing_admin import PairAdminError, reset_pairing, rotate_pairing_secret
from datafoundation.bridge.repository import LoginRepository
from datafoundation.config import Role, load_settings
from datafoundation.startup import check_master_key
from datafoundation.store import Database
from datafoundation.store.sealing import Sealed, platform_aad, unseal
from datafoundation.tenancy.principal import Unauthenticated, resolve_session, session_token_hash
from tests.bridge.test_pairing_org import org_page, pair_result
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_pairing_admin_rotation_reset_and_ambiguous_outcome(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        settings = load_settings(base_env(DF_PAIRING_CODE="zp1_" + "a" * 32), Role.SERVER)
        first = pair_result()
        first["client_secret"] = "zcs_" + secrets.token_urlsafe(32)
        client = ZensClient(
            settings.zens_url,
            transport=httpx.MockTransport(lambda _: httpx.Response(201, json=first)),
        )
        try:
            await check_master_key(db, settings)
            assert await pair_once(db, settings, client)
        finally:
            await client.aclose()
        item = first["installations"][0]
        tenant, iid = UUID(item["tenant_id"]), UUID(item["installation_id"])
        snapshot = org_page()
        user = snapshot["members"]["items"][0]["id"]
        assert await publish_snapshot(db, tenant, iid, parse_pages([snapshot]))
        repo = LoginRepository(db)
        session = secrets.token_urlsafe(32)
        assert await repo.create_session(
            tenant_id=str(tenant),
            installation_id=str(iid),
            user_id=user,
            cookie_hash=session_token_hash(session),
        )
        old = await load_paired_sso(db, settings)
        assert old is not None
        rotated = "zcs_" + secrets.token_urlsafe(32)
        calls = 0
        outcome = "failure"
        previous_until = datetime.now(UTC) + timedelta(minutes=59)

        def rotate(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            assert request.method == "POST"
            if outcome == "failure":
                return httpx.Response(
                    401, json={"error": {"code": "oauth_invalid_client", "message": "private"}}
                )
            if outcome == "ambiguous":
                raise httpx.ReadTimeout("response lost", request=request)
            return httpx.Response(
                200,
                json={"client_secret": rotated, "previous_valid_until": previous_until.isoformat()},
            )

        try:
            with pytest.raises(BridgeError):
                await rotate_pairing_secret(db, settings, transport=httpx.MockTransport(rotate))
            assert calls == 1 and await old.protocol.pairing_current()
            outcome = "ambiguous"
            with pytest.raises(PairAdminError, match="rotation_remote_may_have_succeeded"):
                await rotate_pairing_secret(db, settings, transport=httpx.MockTransport(rotate))
            assert calls == 2
            outcome = "success"
            assert (
                await rotate_pairing_secret(db, settings, transport=httpx.MockTransport(rotate))
                == previous_until
            )
            assert calls == 3 and not await old.protocol.pairing_current()
            async with db.platform() as tx:
                row = await tx.fetchrow(
                    "SELECT * FROM df.platform_secrets WHERE name='zens_client_secret'"
                )
                assert row is not None and row["version"] == 2
                sealed = Sealed(
                    row["kek_id"],
                    row["wrapped_dek"],
                    row["dek_nonce"],
                    row["nonce"],
                    row["ciphertext"],
                )
                assert (
                    unseal(
                        settings.master_key, sealed, platform_aad("zens_client_secret", 2)
                    ).decode()
                    == rotated
                )
            assert (await resolve_session(db, session)).user_id == UUID(user)
            reset = await reset_pairing(db, settings)
            assert reset.changed and reset.tenants_suspended == 1
            assert await load_paired_sso(db, settings) is None
            with pytest.raises(Unauthenticated):
                await resolve_session(db, session)
            async with db.in_tenant(tenant) as tx:
                assert await tx.fetchval("SELECT count(*) FROM df.org_members") == 1
                assert await tx.fetchval("SELECT status FROM df.zens_installations") == "revoked"
            async with db.platform() as tx:
                assert await tx.fetchval("SELECT state FROM df.zens_link WHERE id=1") == "unpaired"
                row = await tx.fetchrow(
                    "SELECT * FROM df.platform_secrets WHERE name='zens_client_secret'"
                )
                assert row is not None and row["version"] == 3
                sealed = Sealed(
                    row["kek_id"],
                    row["wrapped_dek"],
                    row["dek_nonce"],
                    row["nonce"],
                    row["ciphertext"],
                )
                assert (
                    unseal(settings.master_key, sealed, platform_aad("zens_client_secret", 3))
                    != rotated.encode()
                )
            repeated = await reset_pairing(db, settings)
            assert not repeated.changed and repeated.tenants_suspended == 0
        finally:
            await old.aclose()

    run(with_db(migrated_db, body))
