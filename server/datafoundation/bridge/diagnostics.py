"""Read-only current-origin diagnostics for df-admin zens check (14 §2.8, §8.6)."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import ssl
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from datafoundation.bridge.client import BridgeError, ZensClient
from datafoundation.bridge.jwks_store import PersistentJWKS
from datafoundation.bridge.manifest import EXTENSION_KEY, PROTOCOL_VERSION
from datafoundation.bridge.paired_sso import PairedSsoError, _unseal
from datafoundation.bridge.paths import Endpoint
from datafoundation.bridge.service_tokens import ServiceTokenCache
from datafoundation.bridge.tokens import JWKSCache, TokenVerifier, Unauthorized
from datafoundation.config import Settings
from datafoundation.store import Database, StoreError
from datafoundation.store.key_epoch_db import load_db_keyring
from datafoundation.store.sealing import MasterKeyMismatch

_STEPS = ("dns", "tcp", "tls", "jwks", "service_token", "org_version")
_CONNECT_SECONDS = 3.0
_HTTP_SECONDS = 5.0
_MAX_ADDRESSES = 8
_MAX_TENANTS_TO_SCAN = 64


def _set_step(steps: dict[str, str], name: str, category: str) -> None:
    """Write only a declared diagnostic status, never a credential field."""
    if name not in _STEPS:
        raise ValueError("unknown diagnostic step")
    steps[name] = category


def _result(steps: dict[str, str], checked: int = 0, *, ok: bool = False) -> dict[str, object]:
    return {
        "status": "ok" if ok else "not_ready",
        "steps": steps,
        "active_installations_checked": checked,
    }


def _bridge_category(error: BridgeError) -> str:
    # Never relay a remote error string, URL, address or supplied payload.
    if error.status == 429:
        return "retry_later"
    if error.code == "extension_disabled":
        return "extension_disabled"
    if error.status == 401:
        return "unauthorized"
    if error.status == 403:
        return "permission_denied"
    return {
        "transport_failure": "transport_failure",
        "tls_failure": "tls_failure",
        "invalid_response": "invalid_response",
        "response_too_large": "invalid_response",
        "retry_later": "retry_later",
        "token_lifetime_insufficient": "invalid_token",
    }.get(error.code, "remote_failure")


@dataclass(frozen=True)
class _Origin:
    url: str = field(repr=False)
    host: str = field(repr=False)
    port: int
    use_tls: bool


def _origin(settings: Settings) -> _Origin | None:
    try:
        configured = settings.zens_url.rstrip("/")
        parsed = urlsplit(configured)
        if (
            parsed.scheme not in ("https", "http")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
        ):
            return None
        if parsed.scheme == "http":
            # Same production restriction as configuration; additionally
            # verify actual resolved addresses are loopback before any TCP.
            if settings.deploy_mode != "single":
                return None
            try:
                loopback = ipaddress.ip_address(parsed.hostname).is_loopback
            except ValueError:
                loopback = parsed.hostname == "localhost"
            if not loopback:
                return None
        port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
        if not 1 <= port <= 65535:
            return None
        return _Origin(configured, parsed.hostname, port, parsed.scheme == "https")
    except (ValueError, TypeError, AttributeError):
        return None


async def _wire_steps(
    origin: _Origin, settings: Settings, steps: dict[str, str]
) -> ssl.SSLContext | bool | None:
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(_CONNECT_SECONDS):
            infos = await loop.getaddrinfo(
                origin.host,
                origin.port,
                type=socket.SOCK_STREAM,
                proto=socket.IPPROTO_TCP,
            )
    except TimeoutError:
        _set_step(steps, "dns", "dns_timeout")
        return None
    except OSError:
        _set_step(steps, "dns", "dns_failed")
        return None
    if not infos:
        _set_step(steps, "dns", "dns_failed")
        return None
    _set_step(steps, "dns", "ok")
    if not origin.use_tls:
        try:
            if any(not ipaddress.ip_address(info[4][0]).is_loopback for info in infos):
                _set_step(steps, "tcp", "insecure_nonloopback")
                return None
        except ValueError:
            _set_step(steps, "tcp", "insecure_nonloopback")
            return None

    # Addresses come only from the configured origin's actual resolver.
    # Retain the connected socket for the TLS step, preserving hostname SNI
    # and verification and avoiding a second DNS lookup at that step.
    sock: socket.socket | None = None
    deadline = loop.time() + _CONNECT_SECONDS
    for family, kind, proto, _, address in infos[:_MAX_ADDRESSES]:
        if loop.time() >= deadline:
            _set_step(steps, "tcp", "tcp_timeout")
            return None
        candidate: socket.socket | None = None
        try:
            candidate = socket.socket(family, kind, proto)
            candidate.setblocking(False)
            async with asyncio.timeout_at(deadline):
                await loop.sock_connect(candidate, address)
            sock = candidate
            break
        except TimeoutError:
            _set_step(steps, "tcp", "tcp_timeout")
            return None
        except OSError:
            continue
        finally:
            if candidate is not None and candidate is not sock:
                candidate.close()
    if sock is None:
        _set_step(steps, "tcp", "tcp_failed")
        return None
    _set_step(steps, "tcp", "ok")

    if not origin.use_tls:
        sock.close()
        _set_step(steps, "tls", "not_applicable_http")
        return True
    writer: asyncio.StreamWriter | None = None
    try:
        try:
            tls = ssl.create_default_context(cafile=str(settings.zens_ca_file or "") or None)
        except (OSError, ValueError):
            _set_step(steps, "tls", "tls_ca_invalid")
            return None
        try:
            async with asyncio.timeout(_CONNECT_SECONDS):
                _, writer = await asyncio.open_connection(
                    sock=sock,
                    ssl=tls,
                    server_hostname=origin.host,
                    ssl_handshake_timeout=_CONNECT_SECONDS,
                )
            # StreamWriter owns the socket after the successful handshake.
            sock = None
        except ssl.SSLCertVerificationError:
            _set_step(steps, "tls", "tls_untrusted")
            return None
        except TimeoutError:
            _set_step(steps, "tls", "tls_timeout")
            return None
        except (OSError, ValueError):
            _set_step(steps, "tls", "tls_failed")
            return None
        _set_step(steps, "tls", "ok")
        return tls
    finally:
        if sock is not None:
            sock.close()
        if writer is not None:
            writer.close()
            try:
                async with asyncio.timeout(1):
                    await writer.wait_closed()
            except (OSError, TimeoutError):
                pass


@dataclass(frozen=True)
class _Link:
    client_id: UUID
    secret: str = field(repr=False)
    paired_at: datetime
    key_version: int
    key_updated: datetime


async def _link(db: Database, settings: Settings, origin: _Origin) -> tuple[_Link | None, str]:
    try:
        async with db.platform() as tx:
            row = await tx.fetchrow(
                """SELECT state,client_id,issuer,protocol_version,zens_url,base_url,web_origin,
                          paired_at,scopes_allowed FROM df.zens_link WHERE id=1"""
            )
            if row is None or row["state"] != "paired":
                return None, "not_paired"
            key = await tx.fetchrow(
                """SELECT version,kek_id,wrapped_dek,dek_nonce,nonce,ciphertext,updated_at
                   FROM df.platform_secrets WHERE name='zens_client_secret'"""
            )
            if key is None:
                return None, "pairing_invalid"
            ring = await load_db_keyring(tx, settings.master_key, settings.master_key_previous)
        if key is None:
            return None, "pairing_invalid"
        if (
            row["zens_url"] != origin.url
            or row["base_url"] != str(settings.callback_url).rstrip("/")
            or row["web_origin"] != str(settings.public_url).rstrip("/")
            or row["issuer"] != "zens"
            or row["protocol_version"] != PROTOCOL_VERSION
        ):
            return None, "pairing_changed"
        scopes = row["scopes_allowed"]
        if not isinstance(scopes, list) or not all(isinstance(x, str) for x in scopes):
            return None, "pairing_invalid"
        if "org.read" not in scopes:
            return None, "scope_missing"
        if not isinstance(row["paired_at"], datetime) or not isinstance(
            key["updated_at"], datetime
        ):
            return None, "pairing_invalid"
        return _Link(
            UUID(str(row["client_id"])),
            _unseal(ring, key),
            row["paired_at"],
            int(key["version"]),
            key["updated_at"],
        ), "ok"
    except StoreError:
        return None, "database_unavailable"
    except (PairedSsoError, MasterKeyMismatch, KeyError, TypeError, ValueError, OSError):
        return None, "pairing_invalid"


@dataclass(frozen=True)
class _Installation:
    tenant: UUID
    installation: UUID
    account: UUID


async def _choose_installation(db: Database) -> tuple[_Installation | None, str]:
    # This connectivity diagnostic checks one actual eligible installation,
    # never every SaaS tenant or an arbitrary request-controlled identity.
    async with db.platform() as tx:
        tenants = await tx.fetch(
            "SELECT id FROM df.list_tenants() WHERE status='active' ORDER BY id LIMIT $1",
            _MAX_TENANTS_TO_SCAN,
        )
    active_seen = False
    stale_scope_seen = False
    for item in tenants:
        tenant = UUID(str(item["id"]))
        async with db.in_tenant(tenant) as tx:
            row = await tx.fetchrow(
                """SELECT i.installation_id,i.service_account_id,
                       'org.read'=ANY(i.scopes) AS org_scope,
                       i.synced_at>clock_timestamp()-interval '15 minutes' AS fresh
                   FROM df.zens_installations i JOIN df.tenants t ON t.id=i.tenant_id
                   WHERE i.tenant_id=$1 AND t.status='active' AND i.status='active'""",
                tenant,
            )
        if row is None:
            continue
        active_seen = True
        if row["org_scope"] is not True:
            continue
        if row["fresh"] is not True:
            stale_scope_seen = True
            continue
        return _Installation(
            tenant, UUID(str(row["installation_id"])), UUID(str(row["service_account_id"]))
        ), "ok"
    if len(tenants) == _MAX_TENANTS_TO_SCAN:
        return None, "active_installation_scan_limit"
    if stale_scope_seen:
        return None, "installation_stale"
    return None, "no_active_org_scope" if active_seen else "no_active_installation"


async def _current(
    db: Database, settings: Settings, origin: _Origin, link: _Link, installation: _Installation
) -> bool:
    async with db.platform() as tx:
        paired = await tx.fetchval(
            """SELECT EXISTS(SELECT 1 FROM df.zens_link l CROSS JOIN df.platform_secrets p
               WHERE l.id=1 AND l.state='paired' AND l.client_id=$1 AND l.paired_at=$2
               AND p.name='zens_client_secret' AND p.version=$3 AND p.updated_at=$4
               AND l.zens_url=$5 AND l.base_url=$6 AND l.web_origin=$7 AND l.issuer='zens'
               AND l.protocol_version=$8 AND 'org.read'=ANY(l.scopes_allowed))""",
            link.client_id,
            link.paired_at,
            link.key_version,
            link.key_updated,
            origin.url,
            str(settings.callback_url).rstrip("/"),
            str(settings.public_url).rstrip("/"),
            PROTOCOL_VERSION,
        )
    if paired is not True:
        return False
    async with db.in_tenant(installation.tenant) as tx:
        return (
            await tx.fetchval(
                """SELECT EXISTS(SELECT 1 FROM df.zens_installations i
               JOIN df.tenants t ON t.id=i.tenant_id WHERE i.tenant_id=$1 AND t.status='active'
               AND i.status='active' AND i.installation_id=$2 AND i.service_account_id=$3
               AND 'org.read'=ANY(i.scopes)
               AND i.synced_at>clock_timestamp()-interval '15 minutes')""",
                installation.tenant,
                installation.installation,
                installation.account,
            )
            is True
        )


async def check_zens(db: Database, settings: Settings) -> dict[str, object]:
    """Sequential diagnostic for one fresh active installation, read-only."""
    steps = dict.fromkeys(_STEPS, "not_run")
    origin = _origin(settings)
    if origin is None:
        _set_step(steps, "dns", "invalid_origin")
        return _result(steps)
    tls = await _wire_steps(origin, settings, steps)
    if tls is None:
        return _result(steps)
    client: ZensClient | None = None
    checked = 0
    try:
        webclient = ZensClient(origin.url, tls=tls, allow_http=not origin.use_tls)
        client = webclient

        async def public_keys() -> dict[str, Any]:
            # Pure validation only. Do not use the persistent JWKS fetch path,
            # which updates the replication table; this command is read-only.
            document = await webclient.jwks()
            if not PersistentJWKS._validate(document):
                raise BridgeError("jwks_empty")
            return document

        try:
            async with asyncio.timeout(_HTTP_SECONDS):
                document = await public_keys()
        except BridgeError as exc:
            _set_step(
                steps, "jwks", "jwks_empty" if exc.code == "jwks_empty" else _bridge_category(exc)
            )
            return _result(steps)
        except Unauthorized:
            _set_step(steps, "jwks", "invalid_jwks")
            return _result(steps)
        except TimeoutError:
            _set_step(steps, "jwks", "jwks_timeout")
            return _result(steps)
        _set_step(steps, "jwks", "ok")

        try:
            async with asyncio.timeout(_HTTP_SECONDS):
                link, category = await _link(db, settings, origin)
                if link is None:
                    _set_step(steps, "service_token", category)
                    return _result(steps)
                install, category = await _choose_installation(db)
                if install is None:
                    _set_step(steps, "service_token", category)
                    return _result(steps)
                if not await _current(db, settings, origin, link, install):
                    _set_step(steps, "service_token", "pairing_or_installation_changed")
                    return _result(steps)
                cache = JWKSCache(public_keys)
                cache.prime(document, 3600)
                verifier = TokenVerifier(cache, str(link.client_id), EXTENSION_KEY)
                credentials = ServiceTokenCache(
                    webclient,
                    verifier,
                    (str(link.client_id), link.secret),
                    tenant_id=str(install.tenant),
                    installation_id=str(install.installation),
                    account_id=str(install.account),
                )
                checked = 1
                token = await credentials.get()
                claims = await verifier.service_account(
                    token,
                    tenant_id=str(install.tenant),
                    installation_id=str(install.installation),
                    account_id=str(install.account),
                )
                scope = claims.get("scope")
                if not isinstance(scope, str) or "org.read" not in scope.split():
                    _set_step(steps, "service_token", "scope_missing")
                    return _result(steps, checked)
                if not await _current(db, settings, origin, link, install):
                    _set_step(steps, "service_token", "pairing_or_installation_changed")
                    return _result(steps, checked)
        except BridgeError as exc:
            _set_step(steps, "service_token", _bridge_category(exc))
            return _result(steps, checked)
        except Unauthorized:
            _set_step(steps, "service_token", "invalid_token")
            return _result(steps, checked)
        except StoreError:
            _set_step(steps, "service_token", "database_unavailable")
            return _result(steps, checked)
        except (ValueError, TypeError, KeyError):
            _set_step(steps, "service_token", "local_state_invalid")
            return _result(steps, checked)
        except TimeoutError:
            _set_step(steps, "service_token", "service_token_timeout")
            return _result(steps, checked)
        _set_step(steps, "service_token", "ok")

        try:
            async with asyncio.timeout(_HTTP_SECONDS):
                version = await webclient.request(Endpoint.ORG_VERSION, bearer=token)
                if (
                    type(version.get("authz_version")) is not int
                    or version["authz_version"] < 0
                    or not isinstance(version.get("timezone"), str)
                    or not 1 <= len(version["timezone"]) <= 128
                    or "\x00" in version["timezone"]
                ):
                    _set_step(steps, "org_version", "invalid_response")
                    return _result(steps, checked)
                ZoneInfo(version["timezone"])
                if not await _current(db, settings, origin, link, install):
                    _set_step(steps, "org_version", "pairing_or_installation_changed")
                    return _result(steps, checked)
        except BridgeError as exc:
            _set_step(steps, "org_version", _bridge_category(exc))
            return _result(steps, checked)
        except (ZoneInfoNotFoundError, ValueError):
            _set_step(steps, "org_version", "invalid_response")
            return _result(steps, checked)
        except StoreError:
            _set_step(steps, "org_version", "database_unavailable")
            return _result(steps, checked)
        except TimeoutError:
            _set_step(steps, "org_version", "org_version_timeout")
            return _result(steps, checked)
        _set_step(steps, "org_version", "ok")
        return _result(steps, checked, ok=True)
    except (ValueError, OSError):
        # Origin/TLS/client initialization failure, not a raw traceback.
        if steps["jwks"] == "not_run":
            _set_step(steps, "jwks", "transport_failure")
        return _result(steps, checked)
    finally:
        if client is not None:
            try:
                async with asyncio.timeout(1):
                    await client.aclose()
            except (httpx.HTTPError, TimeoutError, OSError):
                pass
