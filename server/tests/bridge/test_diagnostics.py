"""Non-live diagnostics through actual orchestration, crypto and HTTP transport."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import socket
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from datafoundation.bridge import diagnostics as d
from datafoundation.bridge.client import BridgeError, ZensClient
from datafoundation.bridge.paired_auth import _unseal
from datafoundation.bridge.paths import Endpoint
from datafoundation.config import Settings
from datafoundation.store import Database, StoreError
from tests.bridge.test_bridge_edges import legacy_epoch_rows, legacy_test_ring, paired_rows
from tests.bridge.test_token_verifier import b64, encode

pytestmark = [pytest.mark.asyncio, pytest.mark.security]
_RAW = "synthetic-private-error"


class ReadDb:
    """Read-only SQL fake; no mutation method or permissive unknown query."""

    def __init__(self) -> None:
        self.settings, link, key = paired_rows()
        link["scopes_allowed"] = ["org.read"]
        self.link: dict[str, Any] | None = link
        self.key: dict[str, Any] | None = key
        self.tenant, self.install, self.account = (uuid4() for _ in range(3))
        self.tenants = [{"id": self.tenant}]
        self.installation: dict[str, Any] | None = {
            "installation_id": self.install,
            "service_account_id": self.account,
            "fresh": True,
            "org_scope": True,
        }
        self.current: list[Any] = [True] * 6
        self.context: Any = None
        self.fail_at = ""
        self.calls: list[str] = []

    @asynccontextmanager
    async def platform(self) -> AsyncIterator[ReadDb]:
        assert self.context is None
        self.context = "platform"
        try:
            yield self
        finally:
            self.context = None

    @asynccontextmanager
    async def in_tenant(self, tenant: Any) -> AsyncIterator[ReadDb]:
        assert self.context is None and tenant == self.tenant
        self.context = tenant
        try:
            yield self
        finally:
            self.context = None

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        if "FROM df.zens_link" in sql:
            assert self.context == "platform"
            self.calls.append("link")
            if self.fail_at == "link":
                raise StoreError(_RAW)
            return self.link
        if "FROM df.platform_secrets" in sql:
            assert self.context == "platform"
            return self.key
        assert "FROM df.zens_installations" in sql and self.context == self.tenant
        assert args == (self.tenant,)
        return self.installation

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        assert self.context == "platform"
        if "FROM df.key_epoch_state" in sql:
            return legacy_epoch_rows(self.settings)
        assert "df.list_tenants()" in sql
        assert args == (64,)
        return self.tenants

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if self.context == "platform":
            assert "p.version=$3" in sql and "'org.read'=ANY(l.scopes_allowed)" in sql
            assert self.link is not None and self.key is not None
            assert args[:4] == (
                self.link["client_id"],
                self.link["paired_at"],
                self.key["version"],
                self.key["updated_at"],
            )
        else:
            assert self.context == self.tenant and args == (
                self.tenant,
                self.install,
                self.account,
            )
            assert "'org.read'=ANY(i.scopes)" in sql
        self.calls.append("current")
        value = self.current.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


@pytest.mark.parametrize(
    ("url", "mode", "valid"),
    [
        ("https://zens.test/", "single", True),
        ("http://localhost:8080", "single", True),
        ("http://127.0.0.1", "single", True),
        ("http://[::1]", "single", True),
        ("http://localhost", "cluster", False),
        ("http://remote.invalid", "single", False),
        ("https://user:secret@zens.test", "single", False),
        ("https://zens.test/path", "single", False),
        ("https://zens.test?secret=1", "single", False),
        ("https://zens.test#secret", "single", False),
        ("ftp://zens.test", "single", False),
        ("https://zens.test:0", "single", False),
        ("https://zens.test:bad", "single", False),
        ("https://", "single", False),
    ],
)
async def test_configured_origin(url: str, mode: str, valid: bool) -> None:
    settings = cast(Settings, SimpleNamespace(zens_url=url, deploy_mode=mode))
    result = d._origin(settings)
    assert (result is not None) == valid
    if not valid:
        response = await d.check_zens(cast(Database, object()), settings)
        steps = response["steps"]
        assert isinstance(steps, dict)
        assert steps["dns"] == "invalid_origin"


@pytest.mark.parametrize(
    ("fault", "stage", "category"),
    [
        ("dns_timeout", "dns", "dns_timeout"),
        ("dns_error", "dns", "dns_failed"),
        ("dns_empty", "dns", "dns_failed"),
        ("remote", "tcp", "insecure_nonloopback"),
        ("bad_address", "tcp", "insecure_nonloopback"),
        ("tcp_timeout", "tcp", "tcp_timeout"),
        ("tcp_error", "tcp", "tcp_failed"),
        ("ca_error", "tls", "tls_ca_invalid"),
        ("untrusted", "tls", "tls_untrusted"),
        ("tls_timeout", "tls", "tls_timeout"),
        ("tls_error", "tls", "tls_failed"),
        ("close_error", "tls", "ok"),
        ("http", "tls", "not_applicable_http"),
        ("https", "tls", "ok"),
    ],
)
async def test_wire_boundaries(
    monkeypatch: pytest.MonkeyPatch, fault: str, stage: str, category: str
) -> None:
    loop = asyncio.get_running_loop()
    sock = Mock()
    writer = Mock()
    writer.wait_closed = AsyncMock(side_effect=OSError(_RAW) if fault == "close_error" else None)
    address = "192.0.2.1" if fault == "remote" else "bad" if fault == "bad_address" else "127.0.0.1"
    info = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 443))]
    resolve = AsyncMock(
        return_value=[] if fault == "dns_empty" else info,
        side_effect={"dns_timeout": TimeoutError(), "dns_error": OSError(_RAW)}.get(fault),
    )
    connect = AsyncMock(
        side_effect={"tcp_timeout": TimeoutError(), "tcp_error": OSError(_RAW)}.get(fault)
    )
    monkeypatch.setattr(loop, "getaddrinfo", resolve)
    monkeypatch.setattr(loop, "sock_connect", connect)
    monkeypatch.setattr(
        d,
        "socket",
        SimpleNamespace(
            socket=Mock(return_value=sock),
            SOCK_STREAM=socket.SOCK_STREAM,
            IPPROTO_TCP=socket.IPPROTO_TCP,
        ),
    )
    context = ssl.create_default_context()
    monkeypatch.setattr(
        ssl,
        "create_default_context",
        Mock(
            return_value=context,
            side_effect=ValueError(_RAW) if fault == "ca_error" else None,
        ),
    )
    handshake = AsyncMock(
        return_value=(object(), writer),
        side_effect={
            "untrusted": ssl.SSLCertVerificationError(_RAW),
            "tls_timeout": TimeoutError(),
            "tls_error": OSError(_RAW),
        }.get(fault),
    )
    monkeypatch.setattr(asyncio, "open_connection", handshake)
    secure = fault not in {"remote", "bad_address", "http"}
    origin = d._Origin("https://zens.test", "zens.test", 443, secure)
    settings = cast(Settings, SimpleNamespace(zens_ca_file=None))
    steps = dict.fromkeys(d._STEPS, "not_run")
    result = await d._wire_steps(origin, settings, steps)
    assert steps[stage] == category and _RAW not in json.dumps(steps)
    if fault in {"https", "close_error"}:
        assert result is context
        assert handshake.call_args.kwargs["server_hostname"] == "zens.test"
        assert handshake.call_args.kwargs["sock"] is sock
        writer.close.assert_called_once()
        writer.wait_closed.assert_awaited_once()
        sock.close.assert_not_called()
    elif fault == "http":
        assert result is True
        sock.close.assert_called_once()
        handshake.assert_not_awaited()
    else:
        assert result is None
        if fault.startswith("dns") or fault in {"remote", "bad_address"}:
            connect.assert_not_awaited()
        else:
            sock.close.assert_called_once()


@pytest.mark.parametrize(
    ("mode", "step", "category", "checked"),
    [
        ("ok", "org_version", "ok", 1),
        ("unpaired", "service_token", "not_paired", 0),
        ("no_key", "service_token", "pairing_invalid", 0),
        ("changed_origin", "service_token", "pairing_changed", 0),
        ("invalid_scopes", "service_token", "pairing_invalid", 0),
        ("no_scope", "service_token", "scope_missing", 0),
        ("bad_timestamp", "service_token", "pairing_invalid", 0),
        ("invalid_envelope", "service_token", "pairing_invalid", 0),
        ("db_down", "service_token", "database_unavailable", 0),
        ("no_install", "service_token", "no_active_installation", 0),
        ("install_scope", "service_token", "no_active_org_scope", 0),
        ("stale", "service_token", "installation_stale", 0),
        ("scan_limit", "service_token", "active_installation_scan_limit", 0),
        ("before_revoked", "service_token", "pairing_or_installation_changed", 0),
        (
            "before_install_revoked",
            "service_token",
            "pairing_or_installation_changed",
            0,
        ),
        ("after_revoked", "service_token", "pairing_or_installation_changed", 1),
        ("after_org_revoked", "org_version", "pairing_or_installation_changed", 1),
        ("after_org_db_down", "org_version", "database_unavailable", 1),
        ("bad_id", "service_token", "local_state_invalid", 0),
        ("empty_jwks", "jwks", "jwks_empty", 0),
        ("invalid_jwks", "jwks", "invalid_jwks", 0),
        ("jwks_timeout", "jwks", "jwks_timeout", 0),
        ("jwks_denied", "jwks", "permission_denied", 0),
        ("token_timeout", "service_token", "service_token_timeout", 1),
        ("token_denied", "service_token", "unauthorized", 1),
        ("token_signature", "service_token", "invalid_response", 1),
        ("token_scope", "service_token", "scope_missing", 1),
        ("short_token", "service_token", "invalid_token", 1),
        ("org_timeout", "org_version", "org_version_timeout", 1),
        ("org_wrong_type", "org_version", "invalid_response", 1),
        ("org_bad_timezone", "org_version", "invalid_response", 1),
        ("org_rate", "org_version", "retry_later", 1),
    ],
)
async def test_diagnostic_orchestration(
    monkeypatch: pytest.MonkeyPatch, mode: str, step: str, category: str, checked: int
) -> None:
    db = ReadDb()
    settings = db.settings
    link, key, installation = db.link, db.key, db.installation
    assert link is not None and key is not None and installation is not None
    credential = _unseal(await legacy_test_ring(settings), key)
    private = Ed25519PrivateKey.generate()
    kid = "zk_20261224_87654321"
    calls: list[str] = []
    tokens: list[str] = []
    clients: list[ZensClient] = []
    if mode == "unpaired":
        db.link = None
    elif mode == "no_key":
        db.key = None
    elif mode == "changed_origin":
        link["zens_url"] = "https://stale.invalid"
    elif mode == "invalid_scopes":
        link["scopes_allowed"] = ["org.read", 1]
    elif mode == "no_scope":
        link["scopes_allowed"] = ["records.read"]
    elif mode == "bad_timestamp":
        key["updated_at"] = "bad"
    elif mode == "invalid_envelope":
        key["ciphertext"] = bytes(32)
    elif mode == "db_down":
        db.fail_at = "link"
    elif mode in {"no_install", "scan_limit"}:
        db.installation = None
        if mode == "scan_limit":
            db.tenants *= 64
    elif mode == "install_scope":
        installation["org_scope"] = False
    elif mode == "stale":
        installation["fresh"] = False
    elif mode == "before_revoked":
        db.current[0] = False
    elif mode == "before_install_revoked":
        db.current[1] = False
    elif mode == "after_revoked":
        db.current[2] = False
    elif mode == "after_org_revoked":
        db.current[4] = False
    elif mode == "after_org_db_down":
        db.current[4] = StoreError(_RAW)
    elif mode == "bad_id":
        installation["service_account_id"] = "bad"

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)
        assert db.context is None  # no network while a database transaction is held
        if path == Endpoint.JWKS.value:
            if mode == "jwks_timeout":
                raise TimeoutError(_RAW)
            if mode == "jwks_denied":
                return httpx.Response(403, json={"error": {"message": _RAW}})
            jwk = {
                "kid": kid,
                "kty": "OKP",
                "use": "sig",
                "crv": "Ed25519",
                "alg": "EdDSA",
                "x": b64(private.public_key().public_bytes_raw()),
            }
            if mode == "invalid_jwks":
                jwk["kid"] = "invalid"
            return httpx.Response(200, json={"keys": [] if mode == "empty_jwks" else [jwk]})
        if path == Endpoint.OAUTH_EXCHANGE.value:
            raw = base64.b64decode(request.headers["authorization"].removeprefix("Basic ")).decode()
            if not hmac.compare_digest(raw, f"{link['client_id']}:{credential}"):
                raise AssertionError("synthetic credential binding mismatch")
            assert json.loads(request.content) == {
                "grant_type": "client_credentials",
                "tenant_id": str(db.tenant),
            }
            if mode == "token_timeout":
                raise TimeoutError(_RAW)
            if mode == "token_denied":
                return httpx.Response(401, json={"error": {"message": _RAW}})
            now = int(datetime.now(UTC).timestamp())
            claims = {
                "iss": "zens",
                "sub": str(db.account),
                "tid": str(db.tenant),
                "iid": str(db.install),
                "cid": str(link["client_id"]),
                "ext": "df",
                "aud": ["zens-api"],
                "scope": "records.read" if mode == "token_scope" else "org.read",
                "iat": now,
                "exp": now + 600,
                "jti": str(uuid4()),
            }
            prefix = (
                encode({"alg": "EdDSA", "typ": "zens-sa+jwt", "kid": kid}) + "." + encode(claims)
            )
            signer = Ed25519PrivateKey.generate() if mode == "token_signature" else private
            tokens.append(prefix + "." + b64(signer.sign(prefix.encode())))
            return httpx.Response(
                200,
                json={
                    "access_token": tokens[-1],
                    "token_type": "Bearer",
                    "expires_in": 30 if mode == "short_token" else 600,
                    "installation_id": str(db.install),
                    "service_account_id": str(db.account),
                },
            )
        assert path == Endpoint.ORG_VERSION.value
        if not hmac.compare_digest(request.headers["authorization"], "Bearer " + tokens[-1]):
            raise AssertionError("synthetic bearer binding mismatch")
        if mode == "org_timeout":
            raise TimeoutError(_RAW)
        if mode == "org_rate":
            return httpx.Response(429, json={"error": {"message": _RAW}})
        return httpx.Response(
            200,
            json={
                "authz_version": True if mode == "org_wrong_type" else 1,
                "timezone": "private/raw/path" if mode == "org_bad_timezone" else "UTC",
            },
        )

    def client(*args: Any, **kwargs: Any) -> ZensClient:
        result = ZensClient(*args, **kwargs, transport=httpx.MockTransport(respond))
        clients.append(result)
        return result

    async def wire(origin: Any, settings: Any, steps: dict[str, str]) -> bool:
        steps.update(dns="ok", tcp="ok", tls="ok")
        return True

    monkeypatch.setattr(d, "ZensClient", client)
    monkeypatch.setattr(d, "_wire_steps", wire)
    result = await d.check_zens(cast(Database, db), settings)
    assert result["status"] == ("ok" if mode == "ok" else "not_ready")
    steps = result["steps"]
    assert isinstance(steps, dict)
    assert steps[step] == category
    assert result["active_installations_checked"] == checked
    if not checked:
        assert Endpoint.OAUTH_EXCHANGE.value not in calls
    if step != "org_version":
        assert Endpoint.ORG_VERSION.value not in calls
    assert all(c._http.is_closed for c in clients)
    output = json.dumps(result)
    for forbidden in (_RAW, credential, settings.zens_url, "private/raw/path", *tokens):
        if forbidden in output:
            raise AssertionError("diagnostics exposed synthetic sensitive material")


@pytest.mark.parametrize(
    ("code", "status", "category"),
    [
        ("extension_disabled", 403, "extension_disabled"),
        ("tls_failure", None, "tls_failure"),
        ("transport_failure", None, "transport_failure"),
        ("response_too_large", None, "invalid_response"),
        ("retry_later", None, "retry_later"),
        ("arbitrary", 500, "remote_failure"),
    ],
)
async def test_categories_never_echo_remote_error(
    code: str, status: int | None, category: str
) -> None:
    assert d._bridge_category(BridgeError(code, status)) == category
