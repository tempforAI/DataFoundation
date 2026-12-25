"""Compose server SSO and action callbacks from the shared paired credentials."""

from __future__ import annotations

from dataclasses import dataclass, field

import httpx

from datafoundation.actions.backend import ProductionBackend
from datafoundation.actions.callbacks import ActionCallbacks
from datafoundation.actions.runs import Actions
from datafoundation.bridge.client import ZensClient
from datafoundation.bridge.installation_lookup import InstallationRefresh
from datafoundation.bridge.links import zens_web_url
from datafoundation.bridge.paired_auth import PairedAuth, load_paired_auth
from datafoundation.bridge.paired_auth import PairedSsoError as PairedSsoError
from datafoundation.bridge.paired_auth import _unseal as _unseal
from datafoundation.bridge.protocol import ProtocolContext
from datafoundation.bridge.repository import LoginRepository
from datafoundation.bridge.sso import SsoFlow
from datafoundation.config import Role, Settings
from datafoundation.store import Database


@dataclass(frozen=True)
class PairedSso:
    flow: SsoFlow = field(repr=False)
    client: ZensClient = field(repr=False)
    credentials: tuple[str, str] = field(repr=False)
    allowed: tuple[str, ...]
    protocol: ProtocolContext = field(repr=False)
    lookup: InstallationRefresh | None = field(default=None, repr=False)

    auth: PairedAuth | None = field(default=None, repr=False)

    async def aclose(self) -> None:
        await self.client.aclose()


async def load_paired_sso(
    db: Database, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None
) -> PairedSso | None:
    if settings.role is not Role.SERVER:
        raise PairedSsoError()
    auth = await load_paired_auth(db, settings, transport=transport)
    if auth is None:
        return None

    async def is_current() -> bool:
        return await auth.current_scopes(frozenset())

    try:
        repo = LoginRepository(db)
        lookup = InstallationRefresh(repo.installation_exists)
        flow = SsoFlow(
            client=auth.client,
            verifier=auth.verifier,
            store=repo,
            installation=lookup.check,
            client_credentials=auth.credentials,
            public_origin=str(settings.public_url).rstrip("/"),
            authorization_origin=zens_web_url(settings),
            allow_http=settings.deploy_mode == "single",
            pairing_current=is_current,
        )
        return PairedSso(
            flow,
            auth.client,
            auth.credentials,
            auth.allowed,
            ProtocolContext(
                auth.verifier,
                lookup.check,
                repo.claim_replay,
                is_current,
                ActionCallbacks(
                    Actions(
                        db,
                        settings.master_key,
                        ProductionBackend(db, settings),
                        previous=settings.master_key_previous,
                    )
                ),
            ),
            lookup,
            auth,
        )
    except BaseException:
        await auth.aclose()
        raise
