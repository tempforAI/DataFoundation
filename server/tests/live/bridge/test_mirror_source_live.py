"""Actual synthetic PG pair/install and signed read-page consumer.

Mock peer is synthetic transport only; real Go public contract is a separate
component gate. No mirror cursor, record, or lake data is written by reader.
"""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx
import pytest

from datafoundation.bridge.client import BridgeError, ZensClient
from datafoundation.bridge.mirror_source import read_mirror_page
from datafoundation.bridge.pairing import pair_once
from datafoundation.bridge.paths import Endpoint
from datafoundation.config import Role, load_settings
from datafoundation.startup import check_master_key
from datafoundation.store import Database
from tests.bridge.test_pairing_org import pair_result
from tests.bridge.test_sso_flow import Setup, b64
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db

pytestmark = [pytest.mark.live, pytest.mark.security]
_KID = "zk_20261224_12345678"
_CURSOR = "opaque-A+/=?"


def test_worker_actual_pair_and_one_page_no_cursor_commit(migrated_db: MetaDb) -> None:
    async def body(server_db: Database) -> None:
        setup = Setup()
        setup.now = datetime.now(UTC)
        tenant, mirror, record = UUID(setup.tenant), uuid4(), uuid4()
        scopes = ["org.read", "ontology.read", "records.read"]
        calls: list[str] = []
        change_projection = False
        reads = 0

        async def peer(req: httpx.Request) -> httpx.Response:
            nonlocal reads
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
            if path == Endpoint.ORG_VERSION.value:
                return httpx.Response(200, json={"authz_version": 9, "timezone": "UTC"})
            if path == Endpoint.ONTOLOGY.value:
                properties = [{"key": "code", "type": "text"}, {"key": "name", "type": "name"}]
                if change_projection and reads >= 2:
                    properties.pop()
                return httpx.Response(
                    200,
                    json={
                        "seq": 1,
                        "at": "2026-12-25T00:00:00Z",
                        "doc": {
                            "format": 1,
                            "object_types": [
                                {
                                    "key": "equipment",
                                    "status": "active",
                                    "visibility": "normal",
                                    "properties": properties,
                                }
                            ],
                        },
                    },
                )
            assert path == Endpoint.RECORD_CHANGES.value
            assert req.url.params.get("object") == "equipment"
            assert req.url.params.get("cursor") == _CURSOR
            assert req.url.params.get("limit") == "2"
            assert "since" not in req.url.params
            reads += 1
            stamp = "2026-12-25T00:01:00Z"
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "op": "upsert",
                            "id": str(record),
                            "version": 1,
                            "updated_at": stamp,
                            "record": {
                                "id": str(record),
                                "object_type": "equipment",
                                "title": "Synthetic",
                                "data": {"code": "fixture"},
                                "state": "",
                                "state_label": "",
                                "version": 1,
                                "created_by": None,
                                "created_at": stamp,
                                "updated_by": None,
                                "updated_at": stamp,
                            },
                        }
                    ],
                    "next_cursor": "next-opaque",
                    "has_more": False,
                    "watermark": stamp,
                },
            )

        env = base_env(
            DF_TIER="2",
            DF_PUBLIC_URL="https://df.test",
            DF_ZENS_URL="https://zens.test",
            DF_PAIRING_CODE="zp1_" + "a" * 32,
        )
        server_settings = load_settings(env, Role.SERVER, phase=2)
        worker_settings = load_settings(env, Role.WORKER, phase=2)
        bootstrap = ZensClient("https://zens.test", transport=httpx.MockTransport(peer))
        worker_db = await Database.open(
            migrated_db.app_secret, max_size=2, application_name="df-test-mirror-worker"
        )
        try:
            await check_master_key(server_db, server_settings)
            assert await pair_once(server_db, server_settings, bootstrap)
            async with server_db.in_tenant(tenant) as tx:
                await tx.execute(
                    """UPDATE df.tenants SET org_authz_version=9,
                       org_synced_at=clock_timestamp() WHERE id=$1""",
                    tenant,
                )
                await tx.execute(
                    """INSERT INTO df.org_snapshots
                       (tenant_id,authz_version,timezone,generated_at)
                       VALUES($1,9,'UTC',clock_timestamp())""",
                    tenant,
                )
                await tx.execute(
                    """INSERT INTO df.mirror_objects
                       (id,tenant_id,object_key,ontology_seq,cursor)
                       VALUES($1,$2,'equipment',1,$3)""",
                    mirror,
                    tenant,
                    _CURSOR,
                )
            before = len(calls)
            observer = await read_mirror_page(
                worker_db,
                worker_settings,
                tenant,
                mirror,
                limit=2,
                transport=httpx.MockTransport(peer),
            )
            assert observer.tenant == tenant and observer.ontology_seq == 1
            assert observer.org_authz_version == 9 and observer.previous_cursor == _CURSOR
            assert len(observer.page.items) == 1
            assert observer.page.items[0].missing_properties == {"name"}
            assert calls[before:] == [
                Endpoint.OAUTH_EXCHANGE.value,
                Endpoint.JWKS.value,
                Endpoint.ORG_VERSION.value,
                Endpoint.ONTOLOGY.value,
                Endpoint.RECORD_CHANGES.value,
                Endpoint.ONTOLOGY.value,
                Endpoint.ORG_VERSION.value,
            ]
            async with server_db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval("SELECT cursor FROM df.mirror_objects WHERE id=$1", mirror)
                    == _CURSOR
                )
                assert await tx.fetchval("SELECT count(*) FROM df.mirror_runs") == 0
            change_projection = True
            with pytest.raises(BridgeError, match="mirror_ontology_changed"):
                await read_mirror_page(
                    worker_db,
                    worker_settings,
                    tenant,
                    mirror,
                    limit=2,
                    transport=httpx.MockTransport(peer),
                )
            async with server_db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval("SELECT cursor FROM df.mirror_objects WHERE id=$1", mirror)
                    == _CURSOR
                )
                await tx.execute(
                    """UPDATE df.zens_installations
                       SET scopes=array_remove(scopes,'org.read') WHERE tenant_id=$1""",
                    tenant,
                )
            before = len(calls)
            with pytest.raises(BridgeError, match="permission_denied"):
                await read_mirror_page(
                    worker_db,
                    worker_settings,
                    tenant,
                    mirror,
                    transport=httpx.MockTransport(peer),
                )
            assert len(calls) == before
        finally:
            await worker_db.close()
            await bootstrap.aclose()

    run(with_db(migrated_db, body))
