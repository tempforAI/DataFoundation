"""Load SSO only from a current paired link and a sealed platform credential.

No plaintext configuration, no endpoints from the remote JSON are followed, no network on load.
Runtime replacement/rotation requires restart until pairing orchestration is implemented.
"""

from __future__ import annotations

import json
import re
import ssl
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx

from datafoundation.actions.backend import ProductionBackend
from datafoundation.actions.callbacks import ActionCallbacks
from datafoundation.actions.runs import Actions
from datafoundation.bridge.client import ZensClient
from datafoundation.bridge.installation_lookup import InstallationRefresh
from datafoundation.bridge.jwks_store import PersistentJWKS
from datafoundation.bridge.links import zens_web_url
from datafoundation.bridge.paths import AUTHORIZE_PAGE, Endpoint
from datafoundation.bridge.protocol import ProtocolContext
from datafoundation.bridge.repository import LoginRepository
from datafoundation.bridge.sso import SsoFlow
from datafoundation.bridge.tokens import JWKSCache, TokenVerifier
from datafoundation.config import Settings
from datafoundation.store import Database, Row
from datafoundation.store.sealing import DecryptError, Sealed, platform_aad, unseal


class PairedSsoError(Exception):
    def __init__(self) -> None:
        super().__init__("paired_sso_invalid")


@dataclass(frozen=True)
class PairedSso:
    flow: SsoFlow = field(repr=False)
    client: ZensClient = field(repr=False)
    credentials: tuple[str, str] = field(repr=False)
    allowed: tuple[str, ...]
    protocol: ProtocolContext = field(repr=False)
    lookup: InstallationRefresh | None = field(default=None, repr=False)

    async def aclose(self) -> None:
        await self.client.aclose()


def _object(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise PairedSsoError()
    return value


def _unseal(settings: Settings, row: Row) -> str:
    data = Sealed(
        int(row["kek_id"]),
        bytes(row["wrapped_dek"]),
        bytes(row["dek_nonce"]),
        bytes(row["nonce"]),
        bytes(row["ciphertext"]),
    )
    for key in (settings.master_key, settings.master_key_previous):
        if key is None:
            continue
        try:
            value = unseal(key, data, platform_aad("zens_client_secret", int(row["version"])))
        except DecryptError:
            continue
        try:
            secret = value.decode("ascii")
        except UnicodeError:
            raise PairedSsoError() from None
        if not re.fullmatch(r"zcs_[A-Za-z0-9_-]{43}", secret):
            raise PairedSsoError()
        return secret
    raise PairedSsoError()


async def load_paired_sso(
    db: Database, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None
) -> PairedSso | None:
    """Compose one bootstrap client for login/JWKS, not for installation work."""
    async with db.platform() as tx:
        row = await tx.fetchrow(
            """SELECT state,zens_url,client_id,issuer,protocol_version,endpoints,
                      base_url,web_origin,manifest,scopes_allowed,paired_at
               FROM df.zens_link WHERE id=1"""
        )
        if row is None or row["state"] != "paired" or "openid" not in row["scopes_allowed"]:
            return None
        key = await tx.fetchrow(
            """SELECT version,kek_id,wrapped_dek,dek_nonce,nonce,ciphertext,updated_at
               FROM df.platform_secrets WHERE name='zens_client_secret'"""
        )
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
        secret = _unseal(settings, key)
        ca_file = str(settings.zens_ca_file or "")
        tls = ssl.create_default_context(cafile=ca_file or None)
        allow_http = settings.deploy_mode == "single"
        client = ZensClient(zens, tls=tls, allow_http=allow_http, transport=transport)
        paired_at = row["paired_at"]
        key_updated, key_version = key["updated_at"], key["version"]

        async def is_current() -> bool:
            async with db.platform() as tx:
                active = await tx.fetchval(
                    """SELECT EXISTS (
                       SELECT 1 FROM df.zens_link AS l CROSS JOIN df.platform_secrets AS p
                       WHERE l.id=1 AND l.state='paired' AND l.client_id=$1
                         AND l.paired_at=$2 AND 'openid'=ANY(l.scopes_allowed)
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
                )
            return active is True

        repo = LoginRepository(db)
        lookup = InstallationRefresh(repo.installation_exists)
        try:
            replica = PersistentJWKS(db, client, UUID(client_id), paired_at)
            cache = JWKSCache(replica.fetch)
            await replica.preload(cache)
            verifier = TokenVerifier(cache, client_id, "df")
            flow = SsoFlow(
                client=client,
                verifier=verifier,
                store=repo,
                installation=lookup.check,
                client_credentials=(client_id, secret),
                public_origin=public,
                authorization_origin=zens_web_url(settings),
                allow_http=allow_http,
                pairing_current=is_current,
            )
            return PairedSso(
                flow,
                client,
                (client_id, secret),
                tuple(row["scopes_allowed"]),
                ProtocolContext(
                    verifier,
                    lookup.check,
                    repo.claim_replay,
                    is_current,
                    ActionCallbacks(
                        Actions(db, settings.master_key, ProductionBackend(db, settings))
                    ),
                ),
                lookup,
            )
        except BaseException:
            await client.aclose()
            raise
    except (ValueError, TypeError, KeyError, OSError, DecryptError):
        raise PairedSsoError() from None
