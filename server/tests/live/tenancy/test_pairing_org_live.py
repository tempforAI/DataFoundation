"""Real PG: one-use deployment pairing, sealed credential, snapshot revocation."""

from __future__ import annotations

from hashlib import sha256
from uuid import UUID, uuid4

import httpx
import pytest

from datafoundation.bridge.client import ZensClient
from datafoundation.bridge.org_snapshot import parse_pages, publish_snapshot
from datafoundation.bridge.pairing import pair_once, sync_manifest
from datafoundation.bridge.repository import LoginRepository
from datafoundation.config import Role, load_settings
from datafoundation.startup import check_master_key
from datafoundation.store import Database
from datafoundation.store.sealing import Sealed, platform_aad, unseal
from tests.bridge.test_pairing_org import org_page, pair_result
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_pairing_and_snapshot_replace_are_persistent(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        settings = load_settings(base_env(DF_PAIRING_CODE="zp1_" + "a" * 32), Role.SERVER)
        result = pair_result()
        raw = result["installations"][0]
        tid, iid = UUID(raw["tenant_id"]), UUID(raw["installation_id"])
        requested = 0

        def respond(request: httpx.Request) -> httpx.Response:
            nonlocal requested
            requested += 1
            assert request.url.host == "zens.example.test"
            assert "zp1_" in request.content.decode()
            return httpx.Response(201, json=result)

        client = ZensClient(settings.zens_url, transport=httpx.MockTransport(respond))
        try:
            await check_master_key(db, settings)
            assert await pair_once(db, settings, client)
            assert not await pair_once(db, settings, client)
            assert requested == 1
        finally:
            await client.aclose()
        async with db.platform() as tx:
            row = await tx.fetchrow(
                "SELECT * FROM df.platform_secrets WHERE name='zens_client_secret'"
            )
            assert row is not None
            encrypted = Sealed(
                row["kek_id"], row["wrapped_dek"], row["dek_nonce"], row["nonce"], row["ciphertext"]
            )
            assert (
                unseal(
                    settings.master_key,
                    encrypted,
                    platform_aad("zens_client_secret", row["version"]),
                ).decode()
                == result["client_secret"]
            )
            assert result["client_secret"].encode() not in row["ciphertext"]
            assert await tx.fetchval("SELECT state FROM df.zens_link WHERE id=1") == "paired"
        async with db.platform() as tx:
            await tx.execute(
                "UPDATE df.zens_link SET manifest="
                "jsonb_set(manifest,'{version}',to_jsonb($1::text))",
                "0.0.0",
            )
        changes = 0

        def update(request: httpx.Request) -> httpx.Response:
            nonlocal changes
            changes += 1
            assert request.method == "PUT"
            return httpx.Response(
                200,
                json={
                    "protocol_version": "1.0",
                    "status": "active",
                    "scopes": result["scopes"],
                    "manifest_warnings": [],
                },
            )

        update_client = ZensClient(settings.zens_url, transport=httpx.MockTransport(update))
        try:
            credentials = (result["client_id"], result["client_secret"])
            assert await sync_manifest(db, settings, update_client, credentials)
            assert not await sync_manifest(db, settings, update_client, credentials)
            assert changes == 1
        finally:
            await update_client.aclose()
        repo = LoginRepository(db)
        assert await repo.installation_exists(str(tid), str(iid))
        first = org_page()
        user = first["members"]["items"][0]["id"]
        assert await publish_snapshot(db, tid, iid, parse_pages([first]))
        assert not await publish_snapshot(db, uuid4(), iid, parse_pages([first]))
        session = sha256(b"synthetic session").digest()
        assert await repo.create_session(
            tenant_id=str(tid), installation_id=str(iid), user_id=user, cookie_hash=session
        )
        second = org_page()
        second["authz_version"] = 5
        second["members"]["items"][0]["id"] = user
        second["members"]["items"][0]["status"] = "disabled"
        assert await publish_snapshot(db, tid, iid, parse_pages([second]))
        assert not await publish_snapshot(db, tid, iid, parse_pages([first]))
        async with db.in_tenant(tid) as tx:
            assert await tx.fetchval("SELECT authz_version FROM df.org_snapshots") == 5
            assert (
                await tx.fetchval(
                    "SELECT end_reason FROM df.web_sessions WHERE token_hash=$1", session
                )
                == "member_unavailable"
            )

    run(with_db(migrated_db, body))
