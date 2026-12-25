"""Trusted paired credentials shared by server and independent workers.

Workers do not create an SSO flow, action handlers or persistent JWKS refresh.
Their key cache is per job; only signed installation-specific SA grants are used.
"""

from __future__ import annotations

import json
import re
import ssl
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx

from datafoundation.bridge.client import ZensClient
from datafoundation.bridge.jwks_store import PersistentJWKS
from datafoundation.bridge.paths import AUTHORIZE_PAGE, Endpoint
from datafoundation.bridge.tokens import JWKSCache, TokenVerifier, Unauthorized
from datafoundation.config import Role, Settings
from datafoundation.store import Database, Row
from datafoundation.store.key_epoch_db import DbKeyring, LegacyKeyring, load_db_keyring
from datafoundation.store.sealing import DecryptError, MasterKeyMismatch, Sealed, platform_aad


class PairedSsoError(Exception):
    def __init__(self) -> None:
        super().__init__("paired_sso_invalid")


@dataclass(frozen=True)
class PairedAuth:
    client: ZensClient = field(repr=False)
    credentials: tuple[str, str] = field(repr=False)
    allowed: tuple[str, ...]
    verifier: TokenVerifier = field(repr=False)
    current_scopes: Callable[[frozenset[str]], Awaitable[bool]] = field(repr=False)

    async def aclose(self) -> None:
        await self.client.aclose()


def _object(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise PairedSsoError()
    return value


def _unseal(ring: DbKeyring, row: Row) -> str:
    data = Sealed(
        int(row["kek_id"]),
        bytes(row["wrapped_dek"]),
        bytes(row["dek_nonce"]),
        bytes(row["nonce"]),
        bytes(row["ciphertext"]),
    )
    try:
        value = ring.open(data, platform_aad("zens_client_secret", int(row["version"])))
        secret = value.decode("ascii")
    except (DecryptError, MasterKeyMismatch, UnicodeError):
        raise PairedSsoError() from None
    if not re.fullmatch(r"zcs_[A-Za-z0-9_-]{43}", secret):
        raise PairedSsoError()
    return secret


async def load_paired_auth(
    db: Database,
    settings: Settings,
    *,
    required: frozenset[str] = frozenset(),
    transport: httpx.AsyncBaseTransport | None = None,
) -> PairedAuth | None:
    """Load sealed current pairing; never POST pairing or create a login session."""
    async with db.platform() as tx:
        row = await tx.fetchrow(
            """SELECT state,zens_url,client_id,issuer,protocol_version,endpoints,
                      base_url,web_origin,manifest,scopes_allowed,paired_at
               FROM df.zens_link WHERE id=1"""
        )
        if row is None or row["state"] != "paired":
            return None
        scopes = row["scopes_allowed"]
        if not isinstance(scopes, list) or not all(isinstance(scope, str) for scope in scopes):
            raise PairedSsoError()
        if not required.union({"openid"}) <= set(scopes):
            return None
        key = await tx.fetchrow(
            """SELECT version,kek_id,wrapped_dek,dek_nonce,nonce,ciphertext,updated_at
               FROM df.platform_secrets WHERE name='zens_client_secret'"""
        )
        if key is None:
            raise PairedSsoError()
        try:
            ring = await load_db_keyring(tx, settings.master_key, settings.master_key_previous)
        except MasterKeyMismatch:
            raise PairedSsoError() from None
    if key is None:
        raise PairedSsoError()
    try:
        # Every network origin comes from trusted validated Settings, never the pair response.
        # Stored pair origins must match; changed configuration requires re-pairing.
        zens = settings.zens_url.rstrip("/")
        public = str(settings.public_url).rstrip("/")
        callback_base = str(settings.callback_url).rstrip("/")
        if (
            str(row["zens_url"]).rstrip("/") != zens
            or str(row["base_url"]).rstrip("/") != callback_base
            or str(row["web_origin"]).rstrip("/") != public
            or row["issuer"] != "zens"
            or row["protocol_version"] != "1.0"
        ):
            raise PairedSsoError()
        endpoints = _object(row["endpoints"])
        if any(
            endpoints.get(field) != value
            for field, value in {
                "token": Endpoint.OAUTH_EXCHANGE.value,
                "jwks": Endpoint.JWKS.value,
                "userinfo": Endpoint.USERINFO.value,
                "authorize_page": AUTHORIZE_PAGE,
            }.items()
        ):
            raise PairedSsoError()
        manifest = _object(row["manifest"])
        sso_manifest = _object(manifest.get("sso"))
        redirects = sso_manifest.get("redirect_uris")
        if (
            manifest.get("key") != "df"
            or manifest.get("web_origin") != public
            or manifest.get("base_url") != callback_base
            or not isinstance(redirects, list)
            or public + "/sso/callback" not in redirects
            or sso_manifest.get("initiate_login_uri") != public + "/sso/initiate"
        ):
            raise PairedSsoError()
        client_id = str(UUID(str(row["client_id"])))
        secret = _unseal(ring, key)
        ca_file = str(settings.zens_ca_file or "")
        tls = ssl.create_default_context(cafile=ca_file or None)
        allow_http = settings.deploy_mode == "single"
        client = ZensClient(zens, tls=tls, allow_http=allow_http, transport=transport)
        paired_at = row["paired_at"]
        key_updated, key_version = key["updated_at"], key["version"]

        async def current_scopes(needed: frozenset[str]) -> bool:
            if not needed <= set(scopes):
                return False
            async with db.platform() as tx:
                active = await tx.fetchval(
                    """SELECT EXISTS (
                       SELECT 1 FROM df.zens_link AS l CROSS JOIN df.platform_secrets AS p
                       WHERE l.id=1 AND l.state='paired' AND l.client_id=$1
                         AND l.paired_at=$2 AND 'openid'=ANY(l.scopes_allowed)
                         AND $8::text[] <@ l.scopes_allowed
                         AND l.protocol_version='1.0' AND l.issuer='zens'
                         AND l.zens_url=$5 AND l.base_url=$6 AND l.web_origin=$7
                         AND p.name='zens_client_secret' AND p.version=$3 AND p.updated_at=$4
                       )""",
                    UUID(client_id),
                    paired_at,
                    key_version,
                    key_updated,
                    zens,
                    callback_base,
                    public,
                    sorted(needed),
                )
                if active is not True:
                    return False
                # A cached SSO/SA context on a stale old-key node cannot outlive
                # the authoritative epoch activation. The payload's business
                # version/timestamp is unchanged by a legitimate DEK rewrap.
                try:
                    current_ring = await load_db_keyring(
                        tx, settings.master_key, settings.master_key_previous
                    )
                except MasterKeyMismatch:
                    return False
                return not isinstance(current_ring, LegacyKeyring) or current_ring.canary_verified

        async def fresh_keys() -> dict[str, Any]:
            # Worker-owned memory-only cache: no DB transaction spans upstream IO,
            # no global JWKS mutation, and revoked pairing cannot refresh keys.
            if not await current_scopes(required):
                raise Unauthorized()
            doc = await client.jwks()
            PersistentJWKS._validate(doc)
            if not await current_scopes(required):
                raise Unauthorized()
            return doc

        try:
            if settings.role is Role.SERVER:
                replica = PersistentJWKS(db, client, UUID(client_id), paired_at)
                cache = JWKSCache(replica.fetch)
                await replica.preload(cache)
            elif settings.role is Role.WORKER:
                cache = JWKSCache(fresh_keys)
            else:
                raise PairedSsoError()
            verifier = TokenVerifier(cache, client_id, "df")
            return PairedAuth(client, (client_id, secret), tuple(scopes), verifier, current_scopes)
        except BaseException:
            await client.aclose()
            raise
    except (ValueError, TypeError, KeyError, OSError, DecryptError):
        raise PairedSsoError() from None
