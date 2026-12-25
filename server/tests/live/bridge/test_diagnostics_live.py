"""Real current-origin diagnostics against an isolated native TCP/TLS peer and PG."""

from __future__ import annotations

import asyncio
import base64
import hmac
import ipaddress
import json
import secrets
import ssl
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import asyncpg
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.x509.oid import NameOID

from datafoundation.bridge.client import ZensClient
from datafoundation.bridge.diagnostics import check_zens
from datafoundation.bridge.pairing import pair_once
from datafoundation.bridge.paths import Endpoint
from datafoundation.config import Role, load_settings
from datafoundation.startup import check_master_key
from datafoundation.store import Database
from tests.bridge.test_pairing_org import pair_result
from tests.bridge.test_sso_flow import b64
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db


def _tls_fixture(tmp_path: Path) -> tuple[ssl.SSLContext, Path]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    ca = tmp_path / "synthetic-ca.pem"
    secret_key = tmp_path / "synthetic-key.pem"
    ca.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    secret_key.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    secret_key.chmod(0o600)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(ca, secret_key)
    return context, ca


@pytest.mark.live
@pytest.mark.security
@pytest.mark.parametrize("secure", [True, False])
def test_native_zens_diagnostic_readonly_real_tls_and_active_service_account(
    migrated_db: MetaDb, tmp_path: Path, secure: bool
) -> None:
    async def body(db: Database) -> None:
        key = Ed25519PrivateKey.generate()
        wrong = Ed25519PrivateKey.generate()
        cid, tenant, install, account = (uuid4() for _ in range(4))
        credential = "zcs_" + secrets.token_urlsafe(32)
        kid = "zk_20261224_87654321"
        calls: list[str] = []
        mode = "ok"
        last_token: str | None = None
        tls, ca = _tls_fixture(tmp_path)

        def minted() -> str:
            nonlocal last_token
            now = int(datetime.now(UTC).timestamp())
            header = b64(json.dumps({"alg": "EdDSA", "typ": "zens-sa+jwt", "kid": kid}).encode())
            payload = b64(
                json.dumps(
                    {
                        "iss": "zens",
                        "sub": str(account),
                        "tid": str(tenant),
                        "iid": str(install),
                        "cid": str(cid),
                        "ext": "df",
                        "aud": ["zens-api"],
                        "scope": "records.read" if mode == "bad_scope" else "org.read",
                        "iat": now,
                        "exp": now + 600,
                        "jti": str(uuid4()),
                    }
                ).encode()
            )
            prefix = header + "." + payload
            signer = wrong if mode == "bad_signature" else key
            last_token = prefix + "." + b64(signer.sign(prefix.encode()))
            return last_token

        def answer(
            path: str, headers: dict[str, str], body: dict[str, Any]
        ) -> tuple[int, dict[str, Any]]:
            calls.append(path)
            if path == Endpoint.JWKS.value:
                return 200, {
                    "keys": [
                        {
                            "kty": "OKP",
                            "crv": "Ed25519",
                            "use": "sig",
                            "alg": "EdDSA",
                            "kid": kid,
                            "x": b64(key.public_key().public_bytes_raw()),
                        }
                    ]
                }
            if path == Endpoint.PAIR.value:
                doc = pair_result()
                doc["client_id"] = str(cid)
                doc["client_secret"] = credential
                doc["installations"][0] = {
                    "tenant_id": str(tenant),
                    "tenant_name": "Synthetic",
                    "installation_id": str(install),
                    "service_account_id": str(account),
                    "status": "active",
                    "key": "df",
                    "scopes": ["org.read"],
                }
                return 201, doc
            if path == Endpoint.OAUTH_EXCHANGE.value:
                assert headers["authorization"].startswith("Basic ")
                basic = base64.b64decode(headers["authorization"].removeprefix("Basic ")).decode()
                if not hmac.compare_digest(basic, f"{cid}:{credential}"):
                    raise AssertionError("synthetic credential binding mismatch")
                assert body == {"grant_type": "client_credentials", "tenant_id": str(tenant)}
                return 200, {
                    "access_token": minted(),
                    "token_type": "Bearer",
                    "expires_in": 600,
                    "installation_id": str(install),
                    "service_account_id": str(account),
                }
            assert path == Endpoint.ORG_VERSION.value
            if not hmac.compare_digest(headers["authorization"], "Bearer " + str(last_token)):
                raise AssertionError("synthetic token binding mismatch")
            if mode == "bad_org":
                return 200, {"authz_version": 1, "timezone": "private/raw/path"}
            return 200, {"authz_version": 1, "timezone": "UTC"}

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                # The real diagnostic TCP/TLS handshake may close without an
                # HTTP request. No application call is counted in that case.
                try:
                    head = await reader.readuntil(b"\r\n\r\n")
                except (asyncio.IncompleteReadError, ConnectionResetError):
                    return
                lines = head.decode("ascii").split("\r\n")
                _, path, _ = lines[0].split(" ", 2)
                headers = {}
                for line in lines[1:]:
                    if ":" in line:
                        name, value = line.split(":", 1)
                        headers[name.lower()] = value.strip()
                size = int(headers.get("content-length", "0"))
                assert 0 <= size <= 1024 * 1024
                request_body = json.loads(await reader.readexactly(size)) if size else {}
                status, result = answer(path, headers, request_body)
                response = json.dumps(result).encode()
                writer.write(
                    f"HTTP/1.1 {status} Result\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(response)}\r\nConnection: close\r\n\r\n".encode()
                    + response
                )
                await writer.drain()
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except (OSError, ssl.SSLError):
                    pass

        server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=tls if secure else None)
        assert server.sockets
        port = server.sockets[0].getsockname()[1]
        origin = f"https://localhost:{port}" if secure else f"http://127.0.0.1:{port}"
        env = base_env(
            DF_ZENS_URL=origin,
            DF_PUBLIC_URL="https://df.test",
            DF_PAIRING_CODE="zp1_" + "a" * 32,
        )
        if secure:
            env["DF_ZENS_CA_FILE"] = str(ca)
        settings = load_settings(env, Role.SERVER)

        async def stored() -> tuple[object, object, object, object]:
            async with db.platform() as tx:
                link = await tx.fetchrow("SELECT state,updated_at FROM df.zens_link WHERE id=1")
                secret = await tx.fetchrow(
                    "SELECT version,updated_at,ciphertext FROM df.platform_secrets "
                    "WHERE name='zens_client_secret'"
                )
                jwks = await tx.fetchval("SELECT count(*) FROM df.zens_jwks_keys")
            async with db.in_tenant(tenant) as tx:
                inst = await tx.fetchrow(
                    "SELECT scopes,status,synced_at FROM df.zens_installations WHERE tenant_id=$1",
                    tenant,
                )
            return link, secret, jwks, inst

        def safe(result: dict[str, object]) -> None:
            text = json.dumps(result)
            for forbidden in (origin, "127.0.0.1", "localhost:", credential, "private/raw/path"):
                assert forbidden not in text
            if last_token is not None:
                assert last_token not in text

        async with server:
            # Public JWKS can be reached, but diagnostics must not secretly pair.
            result = await check_zens(db, settings)
            assert result["status"] == "not_ready" and result["active_installations_checked"] == 0
            steps = result["steps"]
            assert isinstance(steps, dict) and steps.get("service_token") == "not_paired"
            assert Endpoint.PAIR.value not in calls and Endpoint.OAUTH_EXCHANGE.value not in calls
            safe(result)

            client_tls = ssl.create_default_context(cafile=str(ca)) if secure else True
            bootstrap = ZensClient(origin, tls=client_tls, allow_http=not secure)
            try:
                await check_master_key(db, settings)
                assert await pair_once(db, settings, bootstrap)
            finally:
                await bootstrap.aclose()

            before = await stored()
            result = await check_zens(db, settings)
            assert result == {
                "status": "ok",
                "active_installations_checked": 1,
                "steps": {
                    "dns": "ok",
                    "tcp": "ok",
                    "tls": "ok" if secure else "not_applicable_http",
                    "jwks": "ok",
                    "service_token": "ok",
                    "org_version": "ok",
                },
            }
            safe(result)
            assert (
                await stored() == before
            )  # diagnostic did not update persisted JWKS/pairing/installation
            # Real DB outage: disable connections only for this disposable
            # fixture database and terminate its app sessions. Restore through
            # the separate admin connection even when the assertion fails.
            if secure:
                ds = urlsplit(migrated_db.super_dsn)
                control = await asyncpg.connect(urlunsplit(ds._replace(path="/postgres")))
                dbname = migrated_db.name
                assert dbname.replace("_", "").isalnum()
                try:
                    await control.execute(f'ALTER DATABASE "{dbname}" ALLOW_CONNECTIONS false')
                    await control.fetch(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname=$1 AND usename='df_app'",
                        dbname,
                    )
                    token_count = calls.count(Endpoint.OAUTH_EXCHANGE.value)
                    outage = await check_zens(db, settings)
                    assert outage["status"] == "not_ready"
                    assert outage["active_installations_checked"] == 0
                    outage_steps = outage["steps"]
                    assert isinstance(outage_steps, dict)
                    assert outage_steps.get("service_token") == "database_unavailable"
                    assert calls.count(Endpoint.OAUTH_EXCHANGE.value) == token_count
                    safe(outage)
                finally:
                    await control.execute(f'ALTER DATABASE "{dbname}" ALLOW_CONNECTIONS true')
                    await control.close()
                assert (await check_zens(db, settings))["status"] == "ok"
                assert await stored() == before
            if secure:
                untrusted = load_settings(
                    {k: v for k, v in env.items() if k != "DF_ZENS_CA_FILE"}, Role.SERVER
                )
                n = len(calls)
                result = await check_zens(db, untrusted)
                assert (
                    result["status"] == "not_ready" and result["active_installations_checked"] == 0
                )
                steps = result["steps"]
                assert isinstance(steps, dict) and steps["tls"] == "tls_untrusted"
                assert len(calls) == n
                safe(result)
            for test_mode, step, category in (
                ("bad_scope", "service_token", "scope_missing"),
                ("bad_signature", "service_token", "invalid_response"),
                ("bad_org", "org_version", "invalid_response"),
            ):
                mode = test_mode
                result = await check_zens(db, settings)
                assert (
                    result["status"] == "not_ready" and result["active_installations_checked"] == 1
                )
                steps = result["steps"]
                assert isinstance(steps, dict) and steps[step] == category
                safe(result)
                assert await stored() == before

            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.zens_installations SET scopes=ARRAY['records.read'] "
                    "WHERE tenant_id=$1",
                    tenant,
                )
            mode = "ok"
            token_calls = calls.count(Endpoint.OAUTH_EXCHANGE.value)
            result = await check_zens(db, settings)
            assert result["status"] == "not_ready" and result["active_installations_checked"] == 0
            steps = result["steps"]
            assert isinstance(steps, dict) and steps.get("service_token") == "no_active_org_scope"
            assert calls.count(Endpoint.OAUTH_EXCHANGE.value) == token_calls
            safe(result)
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.zens_installations SET scopes=ARRAY['org.read'],"
                    "synced_at=clock_timestamp()-interval '16 minutes' WHERE tenant_id=$1",
                    tenant,
                )
            stale = await check_zens(db, settings)
            steps = stale["steps"]
            assert isinstance(steps, dict) and steps.get("service_token") == "installation_stale"
            assert stale["active_installations_checked"] == 0
            assert calls.count(Endpoint.OAUTH_EXCHANGE.value) == token_calls
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.zens_installations SET status='disabled' WHERE tenant_id=$1",
                    tenant,
                )
            inactive = await check_zens(db, settings)
            steps = inactive["steps"]
            assert (
                isinstance(steps, dict) and steps.get("service_token") == "no_active_installation"
            )
            assert inactive["active_installations_checked"] == 0
            assert calls.count(Endpoint.OAUTH_EXCHANGE.value) == token_calls

        # A reserved-then-closed synthetic loopback listener proves the actual
        # TCP failure category without contacting a public/real environment.
        dead = await asyncio.start_server(handle, "127.0.0.1", 0)
        assert dead.sockets
        dead_port = dead.sockets[0].getsockname()[1]
        dead.close()
        await dead.wait_closed()
        unreachable = load_settings(
            env | {"DF_ZENS_URL": f"http://127.0.0.1:{dead_port}"}, Role.SERVER
        )
        result = await check_zens(db, unreachable)
        steps = result["steps"]
        assert isinstance(steps, dict) and steps["dns"] == "ok"
        assert steps["tcp"] in {"tcp_failed", "tcp_timeout"}
        assert result["status"] == "not_ready" and result["active_installations_checked"] == 0
        assert f"127.0.0.1:{dead_port}" not in json.dumps(result)

    run(with_db(migrated_db, body))
