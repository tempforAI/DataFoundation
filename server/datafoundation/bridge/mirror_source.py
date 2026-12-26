"""Worker-only bounded public mirror read (03 §7.3; 08 §11.1).

One page from an existing enabled tenant mirror definition; no cursor write,
lake write, dataset registration, user-facing record display or visibility
claim. Only the current paired, already granted service-account scopes can
read. A future claimed job/commit needs its own durable lease and revalidation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

import httpx

from datafoundation.bridge.client import BridgeError
from datafoundation.bridge.paired_auth import PairedAuth, PairedSsoError, load_paired_auth
from datafoundation.bridge.paths import Endpoint
from datafoundation.bridge.service_tokens import ServiceTokenCache
from datafoundation.bridge.tokens import Unauthorized
from datafoundation.config import Role, Settings
from datafoundation.pipeline.mirror_changes import (
    ChangesPage,
    MirrorPageInvalid,
    _cursor,
    _instant,
    _key,
    parse_page,
)
from datafoundation.store import Database, StoreError

log = logging.getLogger(__name__)
# Extra org.read is an already approved scope prerequisite, not a scope request.
_REQUIRED = frozenset({"ontology.read", "records.read", "org.read"})
_GUARD_SECONDS = 5
_PAGE_SECONDS = 35
_CLOSE_SECONDS = 5


@dataclass(frozen=True)
class _Binding:
    installation: UUID
    account: UUID
    authz_version: int
    timezone: str
    object_key: str
    ontology_seq: int | None
    cursor: str | None = field(repr=False)
    updated_at: datetime
    dataset_id: UUID | None


@dataclass(frozen=True)
class _Ontology:
    seq: int
    properties: frozenset[str] = field(repr=False)
    digest: bytes = field(repr=False)


@dataclass(frozen=True)
class MirrorRead:
    """Internal observed read only, not a durable checkpoint.

    A matching seq/doc/org version before and after does not eliminate ABA or
    prove full row/field scope, especially for seq=0. Never expose the page
    via an API or infer inaccessible/unset fields as NULL.
    """

    tenant: UUID
    mirror: UUID
    object_key: str
    ontology_seq: int
    org_authz_version: int
    projection_digest: bytes = field(repr=False)
    previous_cursor: str | None = field(repr=False)
    page: ChangesPage = field(repr=False)


def _version(value: object) -> int:
    if type(value) is not int or not 0 <= value < 2**63:
        raise BridgeError("invalid_response")
    return value


def _uuid(value: object) -> UUID:
    if not isinstance(value, UUID) or value.int == 0:
        raise BridgeError("permission_denied", 403)
    # asyncpg may return its UUID subclass; normalize without accepting strings.
    return UUID(str(value))


def _timezone(value: object) -> str:
    if type(value) is not str or not 1 <= len(value) <= 128 or "\x00" in value:
        raise BridgeError("invalid_response")
    return value


async def _binding(db: Database, tenant: UUID, mirror: UUID) -> _Binding:
    async with db.in_tenant(tenant) as tx:
        row = await tx.fetchrow(
            """SELECT i.installation_id,i.service_account_id,
                      t.org_authz_version,o.timezone,m.object_key,
                      m.ontology_seq,m.cursor,m.updated_at,m.dataset_id
               FROM df.mirror_objects m
               JOIN df.tenants t ON t.id=m.tenant_id
               JOIN df.zens_installations i ON i.tenant_id=t.id
               JOIN df.org_snapshots o ON o.tenant_id=t.id
               WHERE m.tenant_id=$1 AND m.id=$2 AND m.enabled
                 AND m.status='active' AND t.status='active' AND i.status='active'
                 AND i.ext_key='df' AND $3::text[] <@ i.scopes
                 AND i.synced_at>clock_timestamp()-interval '15 minutes'
                 AND i.synced_at<=clock_timestamp()
                 AND t.org_authz_version=o.authz_version
                 AND t.org_synced_at>clock_timestamp()-interval '15 minutes'
                 AND t.org_synced_at<=clock_timestamp()
                 AND o.synced_at>clock_timestamp()-interval '15 minutes'
                 AND o.synced_at<=clock_timestamp()""",
            tenant,
            mirror,
            sorted(_REQUIRED),
        )
    if row is None:
        raise BridgeError("permission_denied", 403)
    try:
        key = _key(row["object_key"])
        seq = row["ontology_seq"]
        cursor = row["cursor"]
        if seq is not None:
            seq = _version(seq)
        if cursor is not None:
            cursor = _cursor(cursor)
            if seq is None:
                raise BridgeError("invalid_request")
        if not isinstance(row["updated_at"], datetime):
            raise BridgeError("invalid_response")
        dataset = row["dataset_id"]
        if dataset is not None:
            dataset = _uuid(dataset)
        return _Binding(
            _uuid(row["installation_id"]),
            _uuid(row["service_account_id"]),
            _version(row["org_authz_version"]),
            _timezone(row["timezone"]),
            key,
            seq,
            cursor,
            row["updated_at"],
            dataset,
        )
    except (MirrorPageInvalid, KeyError, TypeError, ValueError) as exc:
        raise BridgeError("invalid_response") from exc


def _ontology(raw: dict[str, object], key: str) -> _Ontology:
    seq = _version(raw.get("seq"))
    doc = raw.get("doc")
    if (
        type(doc) is not dict
        or type(doc.get("format")) is not int
        or doc["format"] != 1
        or type(doc.get("object_types")) is not list
    ):
        raise BridgeError("invalid_response")
    at = raw.get("at")
    try:
        if seq == 0:
            if at is not None:
                raise MirrorPageInvalid()
        else:
            _instant(at)
        matching = [
            item for item in doc["object_types"] if type(item) is dict and item.get("key") == key
        ]
        if len(matching) != 1:
            raise BridgeError("permission_denied", 403)
        obj = matching[0]
        properties = obj.get("properties")
        if (
            obj.get("status") != "active"
            or obj.get("visibility") not in {"normal", "prominent"}
            or type(properties) is not list
            or len(properties) > 1000
        ):
            raise BridgeError("permission_denied", 403)
        names = set()
        for prop in properties:
            if type(prop) is not dict:
                raise MirrorPageInvalid()
            name = _key(prop.get("key"))
            if name in names or not isinstance(prop.get("type"), str):
                raise MirrorPageInvalid()
            names.add(name)
        # Entire public doc (not only seq or property key set) may change on
        # field/authorization changes, including an unpublished seq=0 export.
        canonical = json.dumps(
            doc, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        if len(canonical) > 1024 * 1024:
            raise MirrorPageInvalid()
    except (MirrorPageInvalid, ValueError, TypeError, UnicodeError, RecursionError):
        raise BridgeError("invalid_response") from None
    return _Ontology(seq, frozenset(names), hashlib.sha256(canonical).digest())


def _org_version(raw: dict[str, object]) -> tuple[int, str]:
    return _version(raw.get("authz_version")), _timezone(raw.get("timezone"))


async def _read(
    db: Database,
    auth: PairedAuth,
    tenant: UUID,
    mirror: UUID,
    binding: _Binding,
    *,
    since: str | None,
    limit: int,
) -> MirrorRead:
    tokens = ServiceTokenCache(
        auth.client,
        auth.verifier,
        auth.credentials,
        tenant_id=str(tenant),
        installation_id=str(binding.installation),
        account_id=str(binding.account),
    )

    async def guard() -> None:
        async with asyncio.timeout(_GUARD_SECONDS):
            if not await auth.current_scopes(_REQUIRED):
                raise BridgeError("permission_denied", 403)
            if await _binding(db, tenant, mirror) != binding:
                raise BridgeError("permission_denied", 403)

    async def request(
        endpoint: Endpoint, *, params: dict[str, str] | None = None
    ) -> dict[str, object]:
        await guard()
        token = await tokens.get()
        try:
            claims = await auth.verifier.service_account(
                token,
                tenant_id=str(tenant),
                installation_id=str(binding.installation),
                account_id=str(binding.account),
            )
        except Unauthorized as exc:
            raise BridgeError("permission_denied", 403) from exc
        scope = claims.get("scope")
        if type(scope) is not str or not _REQUIRED <= set(scope.split()):
            raise BridgeError("permission_denied", 403)
        await guard()
        reply = await auth.client.request(endpoint, bearer=token, params=params)
        await guard()
        return reply

    org_before = _org_version(await request(Endpoint.ORG_VERSION))
    if org_before != (binding.authz_version, binding.timezone):
        raise BridgeError("permission_denied", 403)
    ontology_before = _ontology(await request(Endpoint.ONTOLOGY), binding.object_key)
    if binding.ontology_seq is not None and ontology_before.seq != binding.ontology_seq:
        # A future lifecycle must explicitly reconcile a changed schema. This
        # reader cannot automatically reset or advance the stored cursor.
        raise BridgeError("mirror_ontology_changed")
    params = {"object": binding.object_key, "limit": str(limit)}
    if binding.cursor is not None:
        params["cursor"] = binding.cursor
    elif since is not None:
        params["since"] = since
    raw_page = await request(Endpoint.RECORD_CHANGES, params=params)
    try:
        page = parse_page(
            raw_page,
            object_key=binding.object_key,
            expected_properties=ontology_before.properties,
            previous_cursor=binding.cursor,
            requested_limit=limit,
        )
    except MirrorPageInvalid as exc:
        raise BridgeError("invalid_response") from exc
    ontology_after = _ontology(await request(Endpoint.ONTOLOGY), binding.object_key)
    org_after = _org_version(await request(Endpoint.ORG_VERSION))
    if ontology_after != ontology_before or org_after != org_before:
        raise BridgeError("mirror_ontology_changed")
    await guard()
    return MirrorRead(
        tenant,
        mirror,
        binding.object_key,
        ontology_before.seq,
        org_before[0],
        ontology_before.digest,
        binding.cursor,
        page,
    )


async def read_mirror_page(
    db: Database,
    settings: Settings,
    tenant: UUID,
    mirror: UUID,
    *,
    since: str | None = None,
    limit: int = 200,
    transport: httpx.AsyncBaseTransport | None = None,
) -> MirrorRead:
    """Read one page for a trusted future worker, no external caller endpoint.

    Tenant and mirror id must originate in a claimed job. The real persisted
    enabled mirror fixes object key, previous ontology sequence and cursor;
    the caller cannot substitute a different cursor or object via parameters.
    """
    if settings.role is not Role.WORKER or settings.tier != 2:
        raise BridgeError("permission_denied", 403)
    _uuid(tenant)
    _uuid(mirror)
    if type(limit) is not int or not 1 <= limit <= 500:
        raise BridgeError("invalid_request")
    if since is not None:
        try:
            _instant(since)
        except MirrorPageInvalid as exc:
            raise BridgeError("invalid_request") from exc
    auth: PairedAuth | None = None
    try:
        async with asyncio.timeout(_PAGE_SECONDS):
            binding = await _binding(db, tenant, mirror)
            if binding.cursor is not None and since is not None:
                raise BridgeError("invalid_request")
            auth = await load_paired_auth(db, settings, required=_REQUIRED, transport=transport)
            if auth is None:
                raise BridgeError("permission_denied", 403)
            return await _read(db, auth, tenant, mirror, binding, since=since, limit=limit)
    except PairedSsoError as exc:
        raise BridgeError("permission_denied", 403) from exc
    except (StoreError, TimeoutError) as exc:
        raise BridgeError("zens_unavailable") from exc
    finally:
        if auth is not None:
            try:
                async with asyncio.timeout(_CLOSE_SECONDS):
                    await auth.aclose()
            except (TimeoutError, OSError, httpx.HTTPError):
                log.warning("bridge.worker_mirror_close_failed")
