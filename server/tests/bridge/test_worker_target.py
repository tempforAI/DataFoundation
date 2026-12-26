"""Worker pairing/target guards: sealed test credentials, actual JWT/JWKS, no network."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest

from datafoundation.bridge.client import BridgeError
from datafoundation.bridge.paired_auth import PairedSsoError, load_paired_auth
from datafoundation.bridge.paths import Endpoint
from datafoundation.bridge.worker_target import worker_target
from datafoundation.config import Role, load_settings
from datafoundation.store import Database
from tests.bridge.test_bridge_edges import RecordingDb, paired_rows
from tests.bridge.test_sso_flow import Setup, b64
from tests.support.env import base_env

_KID = "zk_20261224_12345678"
_SCOPES = ["openid", "ontology.read", "records.write"]


@pytest.mark.asyncio
async def test_worker_target_actual_sealed_auth_jwks_binding_and_revocation() -> None:
    server, row, key = paired_rows()
    setup = Setup()
    setup.now = datetime.now(UTC)
    row["client_id"] = UUID(setup.client_id)
    row["scopes_allowed"] = _SCOPES
    row["base_url"] = "http://10.0.0.8:8700"
    manifest = json.loads(row["manifest"])
    manifest["base_url"] = row["base_url"]
    row["manifest"] = json.dumps(manifest)
    env = base_env(
        DF_PUBLIC_URL="https://df.test",
        DF_CALLBACK_URL=row["base_url"],
        DF_ZENS_URL="https://zens.test",
        DF_MASTER_KEY=server.master_key.reveal(),
    )
    settings = load_settings(env, Role.WORKER)
    tenant = UUID(setup.tenant)
    calls: list[str] = []

    class Meta(RecordingDb):
        current = True
        active = True

        async def fetchval(self, sql: str, *args: Any) -> Any:
            if "df.zens_link AS l" in sql:
                assert "p.updated_at=$4" in sql and "$8::text[] <@ l.scopes_allowed" in sql
                assert args[-1] == ["ontology.read", "records.write"]
                return self.current
            assert "i.synced_at" in sql and args[:3] == (
                tenant,
                UUID(setup.install),
                UUID(setup.account),
            )
            return self.active

    db = Meta(
        rows=[
            row,
            key,
            {"installation_id": UUID(setup.install), "service_account_id": UUID(setup.account)},
        ],
        epoch_settings=settings,
    )

    async def respond(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "zens.test"
        path = req.url.path
        calls.append(path)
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
            assert json.loads(req.content) == {
                "grant_type": "client_credentials",
                "tenant_id": setup.tenant,
            }
            claims = setup.base(600) | {
                "ext": "df",
                "sub": setup.account,
                "aud": ["zens-api"],
                "cid": setup.client_id,
                "scope": "ontology.read records.write",
            }
            prefix = b64(json.dumps({"alg": "EdDSA", "typ": "zens-sa+jwt", "kid": _KID}).encode())
            prefix += "." + b64(json.dumps(claims).encode())
            token = prefix + "." + b64(setup.key.sign(prefix.encode()))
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
        assert req.headers["Authorization"].startswith("Bearer ")
        if path == Endpoint.ONTOLOGY.value:
            return httpx.Response(200, json={"seq": 1})
        assert path.endswith("/records/upsert")
        # A legally confirmed effect remains real even though current scope
        # was lost during the call. Continuation authority must fail afterwards.
        db.current = False
        return httpx.Response(
            200,
            json={
                "summary": {"created": 1, "updated": 0, "unchanged": 0, "failed": 0},
                "results": [{"index": 0, "status": "created", "id": str(uuid4()), "version": 1}],
            },
        )

    try:
        wrong_env = env | {"DF_CALLBACK_URL": ""}
        with pytest.raises(PairedSsoError):
            await load_paired_auth(
                cast(Database, RecordingDb(rows=[row, key], epoch_settings=settings)),
                load_settings(wrong_env, Role.WORKER),
                transport=httpx.MockTransport(respond),
            )
        assert not calls
        with pytest.raises(BridgeError, match="permission_denied") as mismatch:
            async with worker_target(
                cast(Database, RecordingDb(rows=[row, key], epoch_settings=settings)),
                load_settings(wrong_env, Role.WORKER),
                tenant,
                transport=httpx.MockTransport(respond),
            ):
                pytest.fail("worker accepted wrong callback origin")
        assert mismatch.value.status == 403
        assert not calls
        with pytest.raises(BridgeError, match="permission_denied"):
            async with worker_target(cast(Database, db), server, tenant):
                pytest.fail("server role unexpectedly created an independent worker target")
        async with worker_target(
            cast(Database, db), settings, tenant, transport=httpx.MockTransport(respond)
        ) as target:
            assert calls == []
            assert (await target.ontology())["seq"] == 1
            assert calls == [
                Endpoint.OAUTH_EXCHANGE.value,
                Endpoint.JWKS.value,
                Endpoint.ONTOLOGY.value,
            ]
            db.active = False
            with pytest.raises(BridgeError, match="permission_denied"):
                await target.ontology()
            assert len(calls) == 3
            db.active = True
            confirmed = await target.upsert("items", "$identity", ({"name": "a"},))
            assert confirmed["summary"]["created"] == 1 and len(calls) == 4
            with pytest.raises(BridgeError, match="master_write_authority_lost"):
                await target.after_commit()
            assert len(calls) == 4
            with pytest.raises(BridgeError, match="permission_denied"):
                await target.ontology()
        db.current = True
        with pytest.raises(BridgeError, match="permission_denied"):
            await target.ontology()
        assert len(calls) == 4
        assert not any(call[0] == "execute" for call in db.calls)  # no persistent JWKS writes

        class CloseFault(httpx.MockTransport):
            async def aclose(self) -> None:
                await super().aclose()
                raise httpx.CloseError("synthetic teardown failure")

        db.rows.extend(
            [
                row,
                key,
                {
                    "installation_id": UUID(setup.install),
                    "service_account_id": UUID(setup.account),
                },
            ]
        )
        async with worker_target(
            cast(Database, db), settings, tenant, transport=CloseFault(respond)
        ) as closed:
            assert (await closed.ontology())["seq"] == 1
        assert len(calls) == 7
        with pytest.raises(BridgeError, match="permission_denied"):
            await closed.ontology()

        # A caller's own exception survives cleanup; never recast it as a
        # transport failure or report a retry merely due to close.
        db.rows.extend(
            [
                row,
                key,
                {
                    "installation_id": UUID(setup.install),
                    "service_account_id": UUID(setup.account),
                },
            ]
        )
        with pytest.raises(ValueError, match="synthetic callback failure"):
            async with worker_target(
                cast(Database, db), settings, tenant, transport=CloseFault(respond)
            ):
                raise ValueError("synthetic callback failure")

    finally:
        await setup.client.aclose()
