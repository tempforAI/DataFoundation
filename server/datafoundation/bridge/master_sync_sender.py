"""Installation-bound public record-upsert client; no user bearer or arbitrary URL."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any
from uuid import UUID

from datafoundation.bridge.client import BridgeError, ZensClient
from datafoundation.bridge.paths import Endpoint, record_upsert_path, valid_record_match
from datafoundation.bridge.service_tokens import ServiceTokenCache
from datafoundation.bridge.tokens import TokenVerifier, Unauthorized


class MasterRecordClient:
    def __init__(
        self,
        client: ZensClient,
        credentials: ServiceTokenCache,
        verifier: TokenVerifier,
        *,
        tenant: UUID,
        installation: UUID,
        account: UUID,
        guard: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._client = client
        self._credentials = credentials
        self._verifier = verifier
        self._tenant = tenant
        self._installation = installation
        self._account = account
        self._guard = guard

    async def _token(self, required_scope: str) -> str:
        if self._guard is not None:
            await self._guard()
        token = await self._credentials.get()
        try:
            claims = await self._verifier.service_account(
                token,
                tenant_id=str(self._tenant),
                installation_id=str(self._installation),
                account_id=str(self._account),
            )
        except Unauthorized as exc:
            raise BridgeError("permission_denied", 403) from exc
        scope = claims.get("scope")
        if not isinstance(scope, str) or required_scope not in scope.split():
            raise BridgeError("permission_denied", 403)
        if self._guard is not None:
            await self._guard()
        return token

    async def ontology(self) -> dict[str, Any]:
        token = await self._token("ontology.read")
        result = await self._client.request(Endpoint.ONTOLOGY, bearer=token)
        if self._guard is not None:
            await self._guard()
        return result

    async def upsert(
        self,
        object_key: str,
        match: str,
        records: Sequence[Mapping[str, object]],
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        try:
            record_upsert_path(object_key)
        except ValueError as exc:
            raise BridgeError("invalid_request") from exc
        if (
            not 1 <= len(records) <= 500
            or type(dry_run) is not bool
            or not valid_record_match(match)
        ):
            raise BridgeError("invalid_request")
        token = await self._token("records.write")
        result = await self._client.request(
            Endpoint.RECORD_UPSERT,
            bearer=token,
            object_key=object_key,
            body={
                "match": match,
                "items": [{"data": dict(row)} for row in records],
                "dry_run": dry_run,
            },
        )
        if self._guard is not None:
            await self._guard()
        return result
