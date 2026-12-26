"""Real signed MCP identity, HTTP source, PostgreSQL policy and locked DuckDB."""

from __future__ import annotations

import asyncio
import base64
import hmac
import ipaddress
import json
import threading
from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from datafoundation.api.app import create_app
from datafoundation.bridge.repository import LoginRepository
from datafoundation.bridge.tokens import JWKSCache, TokenVerifier
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import file_http_source
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.file_http_source import FileHttpSources, SourceDefinition
from datafoundation.connect.http import transport
from datafoundation.connect.http.dataset_routes import router
from datafoundation.connect.repository import SourceConflict
from datafoundation.gateway import api_fetch
from datafoundation.gateway.agent import AgentCaller
from datafoundation.gateway.api_fetch import ApiFetch
from datafoundation.gateway.rewrite import GatewayError
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.live.connect.test_source_epoch_live import _prepared
from tests.live.store.test_key_epoch_db_live import _transition
from tests.support.apptest import StaticReadiness
from tests.support.env import base_env, random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant


def b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


@pytest.mark.live
@pytest.mark.security
@pytest.mark.req("11:11-17")
@pytest.mark.parametrize(
    ("inherited", "oauth_epoch"),
    [
        pytest.param(False, False, id="False"),
        pytest.param(True, False, id="True"),
        pytest.param(False, True, id="oauth-cached-epoch"),
    ],
)
def test_signed_api_post_read_policy(
    migrated_db: MetaDb, monkeypatch: pytest.MonkeyPatch, inherited: bool, oauth_epoch: bool
) -> None:
    env = base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn)
    settings = load_settings(env, Role.SERVER)

    async def body(db: Database) -> None:
        await initialize_source_epoch(db, settings.master_key)
        tenant, other = await new_tenant(db), await new_tenant(db)
        member = await new_member(db, tenant)
        owner = await new_member(db, tenant, identity="owner")
        outsider = await new_member(db, other, identity="owner")
        for tid in (tenant, other):
            async with db.in_tenant(tid) as tx:
                await tx.execute(
                    "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
                )
                await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
                await tx.execute(
                    "UPDATE df.zens_installations SET scopes=ARRAY['agent.tools','openid']"
                )
                await tx.execute(
                    "UPDATE df.web_sessions SET ended_at=clock_timestamp(),end_reason='logout' "
                    "WHERE user_id=$1",
                    member.user_id,
                )
        async with db.platform() as tx:
            client = await tx.fetchval("SELECT client_id FROM df.zens_link WHERE id=1")
        installs: dict[UUID, UUID] = {}
        for tid in (tenant, other):
            async with db.in_tenant(tid) as tx:
                installs[tid] = await tx.fetchval(
                    "SELECT installation_id FROM df.zens_installations"
                )
        requests: list[bytes] = []
        token_requests = 0
        revoke = False
        fail = False

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal token_requests
            try:
                header = await reader.readuntil(b"\r\n\r\n")
                if oauth_epoch and header.startswith(b"POST /token "):
                    # A real client_credentials exchange, not a mocked Reader.
                    headers = dict(
                        (key.lower(), value.strip())
                        for key, value in (
                            line.split(b":", 1) for line in header.split(b"\r\n")[1:] if line
                        )
                    )
                    length = int(headers.get(b"content-length", b"0"))
                    body_bytes = await reader.readexactly(length)
                    expected = b"Basic " + base64.b64encode(
                        b"fixture-client:synthetic-client-secret"
                    )
                    authenticated = (
                        hmac.compare_digest(headers.get(b"authorization", b""), expected)
                        and b"grant_type=client_credentials" in body_bytes
                    )
                    if authenticated:
                        token_requests += 1
                    status = b"200 OK" if authenticated else b"401 Unauthorized"
                    payload = (
                        b'{"access_token":"synthetic-api-token","expires_in":3600}'
                        if authenticated
                        else b'{"error":"invalid_client"}'
                    )
                    writer.write(
                        b"HTTP/1.1 "
                        + status
                        + b"\r\nContent-Type: application/json\r\nConnection: close\r\n"
                        + f"Content-Length: {len(payload)}\r\n\r\n".encode()
                        + payload
                    )
                    await writer.drain()
                    return
                requests.append(header)
                if revoke:
                    async with db.in_tenant(tenant) as tx:
                        await tx.execute("DELETE FROM df.grants")
                        await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
                payload = (
                    b'[{"id":1,"region":"east","phone":"13800001111",'
                    b'"secret":"private","unknown":"leak"},'
                    b'{"id":2,"region":"west","phone":"13900002222","secret":"private2"}]'
                )
                status = b"200 OK"
                if fail:
                    status, payload = b"503 Unavailable", b'{"password":"must-not-leak"}'
                writer.write(
                    b"HTTP/1.1 "
                    + status
                    + b"\r\nContent-Type: application/json\r\nConnection: close\r\n"
                    + f"Content-Length: {len(payload)}\r\n\r\n".encode()
                    + payload
                )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        async def pin(policy: EgressPolicy, host: str, requested: int) -> PinnedTarget:
            assert host == "fixture.test" and requested == port
            return PinnedTarget(host, ipaddress.ip_address("127.0.0.1"), requested)

        monkeypatch.setattr(transport, "pin_target", pin)
        monkeypatch.setattr(file_http_source, "pin_target", pin)
        lake = uuid4()
        names = ("id", "region", "phone", "secret")
        spec = {
            "spec_version": 1,
            "base_url": f"http://fixture.test:{port}",
            "auth": (
                {
                    "type": "oauth2_client_credentials",
                    "token_url": f"http://fixture.test:{port}/token",
                    "client_id": "fixture-client",
                    "secret": "token",
                    "client_auth": "basic",
                }
                if oauth_epoch
                else {"type": "bearer", "secret": "token"}
            ),
            "test_endpoint": "items",
            "read_endpoints": [
                {
                    "key": "items",
                    "name": "Items",
                    "method": "GET",
                    "path": "/items",
                    "realtime": {"enabled": True, "max_rows": 2},
                    "params": {
                        "type": "object",
                        "properties": {"sku": {"type": "string"}},
                        "required": ["sku"],
                        "additionalProperties": False,
                    },
                    "query": {"sku": "{{params.sku}}"},
                    "fields": [
                        {
                            "name": name,
                            "path": "$." + name,
                            "type": "integer" if name == "id" else "string",
                        }
                        for name in names
                    ],
                }
            ],
        }
        owner_principal = await resolve_session(db, owner.token)
        sources = FileHttpSources(db, settings)
        async with server:
            created = await sources.create(
                owner_principal,
                SourceDefinition("api_fixture", "API Fixture", "http_api", spec),
                {
                    "token": Secret(
                        "synthetic-client-secret" if oauth_epoch else "synthetic-api-token"
                    )
                },
            )
            source = created.id
            assert (await sources.test_http(owner_principal, source, {"sku": "probe"})).ok
            enabled = await sources.enable(owner_principal, source)
            assert enabled.lifecycle == "enabled"
        # asyncio.Server context closes listener; start the same fixture again on
        # same port only for this synthetic test, not a user service.
        server = await asyncio.start_server(handle, "127.0.0.1", port)
        async with db.in_tenant(tenant) as tx:
            dataset = await tx.fetchval("SELECT id FROM df.datasets WHERE source_id=$1", source)
            columns = [
                r["id"]
                for r in await tx.fetch(
                    "SELECT id FROM df.dataset_columns WHERE dataset_id=$1 ORDER BY ordinal",
                    dataset,
                )
            ]
            assert len(columns) == 4
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id)
                VALUES($1,$2,'raw','lake','lake','file_snapshot','upload',$3)""",
                lake,
                tenant,
                member.user_id,
            )
            await tx.execute(
                """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                resource_ref,actions,column_default,row_filter)
                VALUES($1,'member',$2,'dataset',$3,ARRAY['discover','query'],'visible',$4::jsonb)""",
                tenant,
                str(member.user_id),
                str(dataset),
                json.dumps(
                    {
                        "inherit_object": {
                            "object": "equipment",
                            "match": "identity",
                            "columns": [str(columns[1])],
                        }
                    }
                    if inherited
                    else {"col": str(columns[1]), "op": "eq", "value": "east"}
                ),
            )
            await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
        app = create_app(settings, db, StaticReadiness(), routers=[router])
        owner_headers = {
            "cookie": f"__Host-df_session={owner.token}; __Host-df_csrf=csrf",
            "x-csrf-token": "csrf",
        }
        outside_headers = {
            "cookie": f"__Host-df_session={outsider.token}; __Host-df_csrf=csrf",
            "x-csrf-token": "csrf",
        }
        path = f"/api/v1/datasets/{dataset}"
        approve = {
            "source_config_version": 1,
            "columns": [
                {"name": "id", "sensitivity": "public", "confirm_sensitivity": True},
                {"name": "region", "sensitivity": "internal", "confirm_sensitivity": True},
                {
                    "name": "phone",
                    "sensitivity": "masked",
                    "mask_fn": "mask_phone",
                    "confirm_sensitivity": True,
                },
                {"name": "secret", "sensitivity": "secret", "confirm_sensitivity": True},
            ],
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://df.test"
        ) as api:
            draft = await api.get(path, headers=owner_headers)
            assert draft.status_code == 200, draft.text
            assert all(c["sensitivity_pending"] for c in draft.json()["columns"])
            assert (await api.get(path, headers=outside_headers)).status_code == 404
            assert (
                await api.patch(path + "/columns", json=approve, headers=outside_headers)
            ).status_code == 404
            assert (
                await api.patch(
                    path + "/columns", json=approve, headers={"cookie": owner_headers["cookie"]}
                )
            ).status_code == 403
            approved = await api.patch(path + "/columns", json=approve, headers=owner_headers)
            assert approved.status_code == 200, approved.text
            assert all(not c["sensitivity_pending"] for c in approved.json()["columns"])
            same = await api.post(path + "/refresh", headers=owner_headers)
            assert same.status_code == 200 and all(
                not c["sensitivity_pending"] for c in same.json()["columns"]
            ), same.text
        private = Ed25519PrivateKey.generate()
        public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)

        async def keys() -> dict[str, object]:
            return {
                "keys": [
                    {
                        "kty": "OKP",
                        "crv": "Ed25519",
                        "alg": "EdDSA",
                        "use": "sig",
                        "kid": "synthetic",
                        "x": b64(public),
                    }
                ]
            }

        verifier = TokenVerifier(JWKSCache(keys), str(client), "df")
        repository = LoginRepository(db)

        async def signed(tid: UUID, user: UUID) -> AgentCaller:
            now = int(SYSTEM_CLOCK.now().timestamp())
            claims = {
                "iss": "zens",
                "aud": ["zens-api", str(client)],
                "ext": "df",
                "cid": str(client),
                "tid": str(tid),
                "iid": str(installs[tid]),
                "sub": str(user),
                "jti": str(uuid4()),
                "iat": now,
                "exp": now + 120,
                "scope": "openid",
                "pur": "tool",
                "trn": str(uuid4()),
                "tcl": "api_fetch",
            }
            header = b64(
                json.dumps({"alg": "EdDSA", "typ": "zens-user+jwt", "kid": "synthetic"}).encode()
            )
            payload = b64(json.dumps(claims).encode())
            token = f"{header}.{payload}." + b64(private.sign(f"{header}.{payload}".encode()))
            verified = await verifier.callback(
                f"Bearer {token}",
                purpose="tool",
                installation=repository.installation_exists,
                tool="api_fetch",
            )
            return AgentCaller(
                UUID(verified["tid"]),
                UUID(verified["sub"]),
                UUID(verified["iid"]),
                UUID(verified["cid"]),
                UUID(verified["trn"]),
                uuid4(),
                verified["tcl"],
                frozenset(verified["scope"].split()),
                verified["exp"],
            )

        mode = "own"

        async def visible(
            tid: UUID, uid: UUID, version: int, obj: str, match: str
        ) -> tuple[bool, tuple[tuple[str, ...], ...], frozenset[str]]:
            assert (tid, uid, version, obj, match) == (
                tenant,
                member.user_id,
                1,
                "equipment",
                "identity",
            )
            if mode == "error":
                raise TimeoutError
            if mode == "changed":
                async with db.in_tenant(tenant) as tx:
                    await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            return False, (() if mode == "empty" else (("east",),)), frozenset()

        async with server:
            service = ApiFetch(db, settings, visible if inherited else None)
            caller = await signed(tenant, member.user_id)
            result = await service.fetch(
                caller, dataset, {"sku": "sku-1", "discard": "SHOULD-NOT-SEND"}
            )
            assert result.columns == ("id", "region", "phone")
            assert result.rows == ((1, "east", "138****1111"),)
            assert b"sku=sku-1" in requests[1] and b"SHOULD-NOT-SEND" not in requests[1]
            assert result.row_count == 1
            assert b"Bearer synthetic-api-token" in requests[1]
            assert len(service._readers) == 1
            if oauth_epoch:
                # Probe and first fetch each used a separate real token exchange.
                assert token_requests == 2 and len(requests) == 2
                key, cached = next(iter(service._readers.items()))
                assert (await service.fetch(caller, dataset, {"sku": "sku-2"})).rows == result.rows
                assert token_requests == 2 and len(requests) == 3
                assert b"Bearer synthetic-api-token" in requests[-1]
                next_master = Secret(random_key())
                await _prepared(migrated_db, settings.master_key, next_master)
                # Same active K1, different generation: the old cached OAuth
                # reader must not reset throttling or send its cached token.
                with pytest.raises(GatewayError, match="permission_denied"):
                    await service.fetch(caller, dataset, {"sku": "prepared"})
                assert token_requests == 2 and len(requests) == 3
                assert len(service._readers) == 1 and service._readers[key] is cached

                await _transition(migrated_db, "rewrapping", 2, 1, 4)
                with pytest.raises(GatewayError, match="permission_denied"):
                    await service.fetch(caller, dataset, {"sku": "old-node"})
                assert token_requests == 2 and len(requests) == 3
                assert len(service._readers) == 1 and service._readers[key] is cached

                # A different process/cache with authorized K2 + K1 previous
                # still reads the actual sealed K1 client secret until rewrap.
                fresh_settings = load_settings(
                    env
                    | {
                        "DF_MASTER_KEY": next_master.reveal(),
                        "DF_MASTER_KEY_PREVIOUS": settings.master_key.reveal(),
                    },
                    Role.SERVER,
                )
                fresh = ApiFetch(db, fresh_settings)
                assert (await fresh.fetch(caller, dataset, {"sku": "new-node"})).rows == result.rows
                assert token_requests == 3 and len(requests) == 4
                assert len(fresh._readers) == 1 and fresh._readers[key] is not cached
                assert (
                    await fresh.fetch(caller, dataset, {"sku": "new-cached"})
                ).rows == result.rows
                assert token_requests == 3 and len(requests) == 5
                assert b"Bearer synthetic-api-token" in requests[-1]
                return
            with pytest.raises(GatewayError, match="api_params_invalid"):
                await service.fetch(caller, dataset, {})
            assert len(requests) == 2
            foreign = await signed(other, outsider.user_id)
            with pytest.raises(GatewayError, match="dataset_not_found"):
                await service.fetch(foreign, dataset, {"sku": "x"})
            with pytest.raises(GatewayError, match="unauthorized"):
                await service.fetch(replace(caller, exp=1), dataset, {"sku": "x"})
            with pytest.raises(GatewayError, match="api_params_invalid"):
                await service.fetch(replace(caller, tool="sql_query"), dataset, {"sku": "x"})
            assert len(requests) == 2
            if inherited:
                mode = "error"
                with pytest.raises(GatewayError, match="zens_unavailable"):
                    await service.fetch(caller, dataset, {"sku": "timeout"})
                mode = "changed"
                with pytest.raises(GatewayError, match="permission_denied"):
                    await service.fetch(caller, dataset, {"sku": "changed"})
                mode = "own"
                assert len(requests) == 2
            # Two independent ApiFetch instances, different signed tenant.
            # Cancelling the first native job must not prematurely admit second.
            started, release, closed = threading.Event(), threading.Event(), threading.Event()
            real_project = api_fetch._project

            def delayed(*args: Any) -> Any:
                started.set()
                assert release.wait(4)
                try:
                    return real_project(*args)
                finally:
                    closed.set()

            monkeypatch.setattr(api_fetch, "_project", delayed)
            first = asyncio.create_task(service.fetch(caller, dataset, {"sku": "cancel"}))
            second = None
            try:
                assert await asyncio.to_thread(started.wait, 2)
                first.cancel()
                second = asyncio.create_task(
                    ApiFetch(db, settings).fetch(foreign, dataset, {"sku": "foreign"})
                )
                await asyncio.sleep(0.1)
                assert not first.done() and not second.done() and not closed.is_set()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await first
                with pytest.raises(GatewayError, match="dataset_not_found"):
                    await second
                assert closed.is_set()
            finally:
                release.set()
                monkeypatch.setattr(api_fetch, "_project", real_project)
            # The native projection must not hold the tenant policy lock.
            # An actual concurrent grant deletion commits before native close.
            started.clear()
            release.clear()
            closed.clear()
            monkeypatch.setattr(api_fetch, "_project", delayed)
            in_native = asyncio.create_task(
                service.fetch(caller, dataset, {"sku": "native-revoke"})
            )
            try:
                assert await asyncio.to_thread(started.wait, 2)
                async with asyncio.timeout(1):
                    async with db.in_tenant(tenant) as tx:
                        await tx.execute(
                            "DELETE FROM df.grants WHERE resource_type='dataset' "
                            "AND resource_ref=$1",
                            str(dataset),
                        )
                        await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
                assert not in_native.done() and not closed.is_set()
                release.set()
                with pytest.raises(
                    GatewayError,
                    match="dataset_not_found|permission_denied|dataset_query_forbidden",
                ):
                    await in_native
                assert closed.is_set()
            finally:
                release.set()
                monkeypatch.setattr(api_fetch, "_project", real_project)
            # Dedicated synthetic administrator restores fixture grant.
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """INSERT INTO df.grants(tenant_id,subject_type,subject_ref,resource_type,
                    resource_ref,actions,column_default,row_filter)
                    VALUES($1,'member',$2,'dataset',$3,ARRAY['discover','query'],'visible',$4::jsonb)""",
                    tenant,
                    str(member.user_id),
                    str(dataset),
                    json.dumps(
                        {
                            "inherit_object": {
                                "object": "equipment",
                                "match": "identity",
                                "columns": [str(columns[1])],
                            }
                        }
                        if inherited
                        else {"col": str(columns[1]), "op": "eq", "value": "east"}
                    ),
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            fail = True
            with pytest.raises(GatewayError, match="http_upstream_error") as err:
                await service.fetch(caller, dataset, {"sku": "x"})
            assert "must-not-leak" not in str(err.value)
            fail = False
            # Old grants remain attached only to retired column identities.
            impact = await sources._sources.impact(owner_principal, source)
            await sources.disable_http(owner_principal, source, impact.digest)
            endpoints = spec["read_endpoints"]
            assert isinstance(endpoints, list) and len(endpoints) == 1
            assert isinstance(endpoints[0], dict)
            changed_spec = {
                **spec,
                "read_endpoints": [{**endpoints[0], "path": "/items2"}],
            }
            changed = await sources.update_http_config(owner_principal, source, 1, changed_spec)
            assert changed.config_version == 2
            with pytest.raises(SourceConflict):
                await sources.enable(owner_principal, source)
            assert (await sources.test_http(owner_principal, source, {"sku": "probe2"})).ok
            await sources.enable(owner_principal, source)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://df.test"
            ) as api:
                current = await api.get(path, headers=owner_headers)
                assert current.status_code == 200, current.text
                assert (
                    current.json()["id"] == str(dataset)
                    and current.json()["source_config_version"] == 2
                )
                assert all(c["sensitivity_pending"] for c in current.json()["columns"])
                assert set(c["id"] for c in current.json()["columns"]).isdisjoint(
                    str(c) for c in columns
                )
                assert (
                    await api.patch(path + "/columns", json=approve, headers=owner_headers)
                ).status_code == 409
                with pytest.raises(GatewayError, match="dataset_query_forbidden"):
                    await service.fetch(caller, dataset, {"sku": "x"})
                accepted = await api.patch(
                    path + "/columns",
                    json={**approve, "source_config_version": 2},
                    headers=owner_headers,
                )
                assert accepted.status_code == 200, accepted.text
                fresh_region = next(
                    c["id"] for c in accepted.json()["columns"] if c["name"] == "region"
                )
                if inherited:
                    # Removed identity binding is invalid, not an empty set
                    # from a current, valid policy. It must fail closed.
                    with pytest.raises(GatewayError, match="dataset_query_forbidden"):
                        await service.fetch(caller, dataset, {"sku": "x"})
                else:
                    denied_rows = await service.fetch(caller, dataset, {"sku": "x"})
                    assert denied_rows.rows == ()
            async with db.in_tenant(tenant) as tx:
                # Fixture simulates explicit administrator repair of the now-invalid old row grant.
                await tx.execute(
                    "UPDATE df.grants SET row_filter=$1::jsonb "
                    "WHERE resource_type='dataset' AND resource_ref=$2",
                    json.dumps(
                        {
                            "inherit_object": {
                                "object": "equipment",
                                "match": "identity",
                                "columns": [fresh_region],
                            }
                        }
                        if inherited
                        else {"col": fresh_region, "op": "eq", "value": "east"}
                    ),
                    str(dataset),
                )
                await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
            repaired = await service.fetch(caller, dataset, {"sku": "x"})
            assert repaired.rows == ((1, "east", "138****1111"),)
            revoke = True
            with pytest.raises(
                GatewayError, match="dataset_not_found|permission_denied|dataset_query_forbidden"
            ):
                await service.fetch(caller, dataset, {"sku": "x"})
            assert len(service._readers) == 2
            async with db.in_tenant(tenant) as tx:
                entries = await tx.fetch(
                    "SELECT status,rows_returned,sql_text,columns::text,grants::text "
                    "FROM df.access_log WHERE agent_turn_id=$1",
                    caller.turn_id,
                )
                assert sum(e["status"] == "ok" and e["rows_returned"] == 1 for e in entries) == 2
                assert all("private" not in str(e) and "sku-1" not in str(e) for e in entries)
                assert any('"mask"' in e["columns"] for e in entries)
                assert any(e["status"] == "cancelled" for e in entries)

    run(with_db(migrated_db, body))
