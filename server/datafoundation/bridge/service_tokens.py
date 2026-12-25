"""Installation-bound client-credentials token cache (03 §13.9)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from datafoundation.bridge.client import BridgeError, ZensClient
from datafoundation.bridge.paths import Endpoint
from datafoundation.bridge.tokens import TokenVerifier, Unauthorized
from datafoundation.clock import SYSTEM_CLOCK


def _wall_time() -> float:
    return SYSTEM_CLOCK.now().timestamp()


class ServiceTokenCache:
    def __init__(
        self,
        client: ZensClient,
        verifier: TokenVerifier,
        credentials: tuple[str, str],
        *,
        tenant_id: str,
        installation_id: str,
        account_id: str,
        now: Callable[[], float] = _wall_time,
    ) -> None:
        self._client = client
        self._verifier = verifier
        self._credentials = credentials
        self._tenant = tenant_id
        self._installation = installation_id
        self._account = account_id
        self._now = now
        self._token: str | None = None
        self._expires = float("-inf")
        self._lock = asyncio.Lock()

    async def get(
        self,
        *,
        recovery_probe: bool = False,
        authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> str:
        async with self._lock:
            if authorize is not None:
                await authorize()
            if not recovery_probe:
                self._client.ensure_available()
                if self._token is not None and self._now() < self._expires - 60:
                    return self._token
            # Failed refresh never returns an expired/7-day fallback token.
            self._token = None
            result = await self._client.request(
                Endpoint.OAUTH_EXCHANGE,
                basic=self._credentials,
                body={"grant_type": "client_credentials", "tenant_id": self._tenant},
                recovery_probe=recovery_probe,
            )
            token, expires_in = result.get("access_token"), result.get("expires_in")
            if (
                not isinstance(token, str)
                or result.get("token_type") != "Bearer"
                or type(expires_in) is not int
                or not 0 < expires_in <= 600
                or result.get("installation_id") != self._installation
                or result.get("service_account_id") != self._account
            ):
                raise BridgeError("invalid_response")
            try:
                claims = await self._verifier.service_account(
                    token,
                    tenant_id=self._tenant,
                    installation_id=self._installation,
                    account_id=self._account,
                )
            except Unauthorized:
                raise BridgeError("invalid_response") from None
            self._expires = min(float(claims["exp"]), self._now() + expires_in)
            if self._expires <= self._now() + 60:
                raise BridgeError("token_lifetime_insufficient")
            self._token = token
            if recovery_probe:
                self._client.mark_recovered()
            return token
