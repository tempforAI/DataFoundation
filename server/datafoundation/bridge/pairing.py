"""One-use deployment pairing; persisted credentials use the platform envelope.

14 §4.2: a cross-process advisory transaction lock prevents competing pairing requests.
Only the configured origin is contacted. Installation provisioning is separately idempotent.
"""

from __future__ import annotations

import hmac
import json
import re
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from datafoundation.bridge.client import ZensClient
from datafoundation.bridge.manifest import EXTENSION_KEY, PROTOCOL_VERSION, SCOPES, manifest
from datafoundation.bridge.paired_auth import PairedSsoError, _unseal
from datafoundation.bridge.paths import AUTHORIZE_PAGE, OPEN_API_PREFIX, Endpoint
from datafoundation.config import Secret, Settings
from datafoundation.store import Database, StoreError, Tx
from datafoundation.store.key_epoch_db import load_db_keyring, seal_for_write
from datafoundation.store.sealing import MasterKeyMismatch, platform_aad
from datafoundation.tenancy.provision import Installation, provision_tenant


class PairingError(Exception):
    """No remote data or credential material in exception text."""

    def __init__(self, code: str = "invalid_pair_result") -> None:
        super().__init__(code)


def _uuid(value: Any) -> UUID:
    if not isinstance(value, str):
        raise PairingError()
    try:
        result = UUID(value)
    except ValueError:
        raise PairingError() from None
    if str(result) != value:
        raise PairingError()
    return result


def _strings(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise PairingError()
    if len(set(value)) != len(value):
        raise PairingError()
    return tuple(value)


@dataclass(frozen=True)
class PairResult:
    client_id: UUID
    credential: str = field(repr=False)
    timezone: str
    allowed: tuple[str, ...]
    endpoints: dict[str, str]
    installations: tuple[tuple[UUID, Installation], ...]
    warning_codes: tuple[str, ...]


def parse_installations(
    value: Any, allowed: tuple[str, ...]
) -> tuple[tuple[UUID, Installation], ...]:
    if not isinstance(value, list):
        raise PairingError()
    rows: list[tuple[UUID, Installation]] = []
    seen: set[UUID] = set()
    installation_ids: set[UUID] = set()
    account_ids: set[UUID] = set()
    for item in value:
        if not isinstance(item, dict):
            raise PairingError()
        tid = _uuid(item.get("tenant_id"))
        iid = _uuid(item.get("installation_id"))
        account = _uuid(item.get("service_account_id"))
        scopes = _strings(item.get("scopes"))
        status, name = item.get("status"), item.get("tenant_name", "")
        if (
            item.get("key") != EXTENSION_KEY
            or tid in seen
            or iid in installation_ids
            or account in account_ids
            or status not in ("active", "disabled", "revoked")
            or not isinstance(name, str)
            or len(name) > 100
            or not set(scopes) <= set(allowed) & set(SCOPES)
        ):
            raise PairingError()
        seen.add(tid)
        installation_ids.add(iid)
        account_ids.add(account)
        rows.append((tid, Installation(iid, account, status, scopes, name)))
    return tuple(rows)


def parse_pair_result(body: dict[str, Any]) -> PairResult:
    identity = _uuid(body.get("client_id"))
    secret = body.get("client_secret")
    timezone = body.get("timezone")
    if (
        body.get("issuer") != "zens"
        or body.get("protocol_version") != PROTOCOL_VERSION
        or not isinstance(secret, str)
        or not re.fullmatch(r"zcs_[A-Za-z0-9_-]{43}", secret)
        or not isinstance(timezone, str)
    ):
        raise PairingError()
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise PairingError() from None
    scopes = body.get("scopes")
    if not isinstance(scopes, dict):
        raise PairingError()
    requested, allowed = _strings(scopes.get("requested")), _strings(scopes.get("allowed"))
    if set(requested) != set(SCOPES) or not set(requested) <= set(allowed):
        raise PairingError()
    endpoints = body.get("endpoints")
    expected = {
        "token": Endpoint.OAUTH_EXCHANGE.value,
        "jwks": Endpoint.JWKS.value,
        "userinfo": Endpoint.USERINFO.value,
        "authorize_page": AUTHORIZE_PAGE,
        "open_api": OPEN_API_PREFIX,
    }
    if not isinstance(endpoints, dict) or any(endpoints.get(k) != v for k, v in expected.items()):
        raise PairingError()
    warnings = _strings(body.get("manifest_warnings", []))
    # Do not persist arbitrary remote strings in operational diagnostics.
    warnings = tuple(w for w in warnings if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", w))
    return PairResult(
        identity,
        secret,
        timezone,
        allowed,
        expected,
        parse_installations(body.get("installations"), allowed),
        warnings,
    )


async def _persist(
    tx: Tx, settings: Settings, result: PairResult, document: dict[str, Any]
) -> None:
    version = int(
        await tx.fetchval(
            "SELECT COALESCE((SELECT version FROM df.platform_secrets "
            "WHERE name='zens_client_secret'),0)+1"
        )
    )
    sealed = await seal_for_write(
        tx,
        settings.master_key,
        result.credential.encode(),
        platform_aad("zens_client_secret", version),
        previous=settings.master_key_previous,
    )
    await tx.execute(
        """INSERT INTO df.platform_secrets
             (name,version,kek_id,wrapped_dek,dek_nonce,nonce,ciphertext)
           VALUES('zens_client_secret',$1,$2,$3,$4,$5,$6)
           ON CONFLICT(name) DO UPDATE SET version=EXCLUDED.version,kek_id=EXCLUDED.kek_id,
             wrapped_dek=EXCLUDED.wrapped_dek,dek_nonce=EXCLUDED.dek_nonce,
             nonce=EXCLUDED.nonce,ciphertext=EXCLUDED.ciphertext,updated_at=clock_timestamp()""",
        version,
        sealed.kek_id,
        sealed.wrapped_dek,
        sealed.dek_nonce,
        sealed.nonce,
        sealed.ciphertext,
    )
    await tx.execute("DELETE FROM df.zens_jwks_keys")
    await tx.execute(
        """INSERT INTO df.zens_link
             (id,state,zens_url,client_id,issuer,protocol_version,endpoints,timezone,
              scopes_requested,scopes_allowed,manifest,base_url,web_origin,manifest_warnings,
              paired_at,last_attempt_at)
           VALUES(1,'paired',$1,$2,'zens',$3,$4,$5,$6,$7,$8,$9,$10,$11,
                  clock_timestamp(),clock_timestamp())
           ON CONFLICT(id) DO UPDATE SET state=EXCLUDED.state,zens_url=EXCLUDED.zens_url,
             client_id=EXCLUDED.client_id,issuer=EXCLUDED.issuer,
             protocol_version=EXCLUDED.protocol_version,endpoints=EXCLUDED.endpoints,
             timezone=EXCLUDED.timezone,scopes_requested=EXCLUDED.scopes_requested,
             scopes_allowed=EXCLUDED.scopes_allowed,manifest=EXCLUDED.manifest,
             base_url=EXCLUDED.base_url,web_origin=EXCLUDED.web_origin,
             manifest_warnings=EXCLUDED.manifest_warnings,paired_at=EXCLUDED.paired_at,
             last_attempt_at=EXCLUDED.last_attempt_at,last_error_code='',last_error_detail=NULL,
             updated_at=clock_timestamp()""",
        settings.zens_url.rstrip("/"),
        result.client_id,
        PROTOCOL_VERSION,
        json.dumps(result.endpoints),
        result.timezone,
        list(SCOPES),
        list(result.allowed),
        json.dumps(document),
        document["base_url"],
        document["web_origin"],
        list(result.warning_codes),
    )


async def pair_once(db: Database, settings: Settings, client: ZensClient) -> bool:
    """Exchange a configured code only if the DB is unpaired. No implicit reset.

    Remote one-time operation cannot be rolled back if local persistence fails.
    In that case the operator must obtain a replacement pairing code.
    """
    code = settings.pairing_code
    if not isinstance(code, Secret):
        return False
    document = manifest(settings)
    remote_received = False
    try:
        async with db.platform() as tx:
            locked = await tx.fetchval(
                "SELECT pg_try_advisory_xact_lock(df.advisory_key('df_pairing'))"
            )
            if locked is not True:
                return False
            state = await tx.fetchval("SELECT state FROM df.zens_link WHERE id=1")
            if state is not None and state != "unpaired":
                return False
            # Do not consume a one-use remote code if we already know this node
            # cannot write the active era. No epoch lock/snapshot crosses HTTP:
            # _persist resolves again inside the actual write transaction.
            await load_db_keyring(
                tx, settings.master_key, settings.master_key_previous, for_write=True
            )
            body = await client.request(
                Endpoint.PAIR,
                body={
                    "pairing_code": code.reveal(),
                    "manifest": document,
                },
            )
            remote_received = True
            result = parse_pair_result(body)
            await _persist(tx, settings, result, document)
    except (MasterKeyMismatch, StoreError) as exc:
        if remote_received:
            raise PairingError("pairing_remote_may_have_succeeded") from None
        if isinstance(exc, MasterKeyMismatch):
            raise PairingError("master_key_mismatch") from None
        raise
    # Credentials must be durable first. Subsequent installation polling retries provisioning.
    for tid, row in result.installations:
        if row.status == "active":
            await provision_tenant(db, tid, row)
    return True


async def _manifest_credential_current(
    tx: Tx, settings: Settings, credentials: tuple[str, str]
) -> None:
    """No cached credential or epoch authorization grants a remote write."""
    key = await tx.fetchrow(
        """SELECT version,kek_id,wrapped_dek,dek_nonce,nonce,ciphertext
           FROM df.platform_secrets WHERE name='zens_client_secret'"""
    )
    if key is None:
        raise PairingError("pairing_changed")
    try:
        ring = await load_db_keyring(
            tx, settings.master_key, settings.master_key_previous, for_write=True
        )
        if not hmac.compare_digest(_unseal(ring, key), credentials[1]):
            raise PairingError("pairing_changed")
    except (MasterKeyMismatch, PairedSsoError):
        raise PairingError("master_key_mismatch") from None


async def sync_manifest(
    db: Database, settings: Settings, client: ZensClient, credentials: tuple[str, str]
) -> bool:
    """Submit changed manifest only for the existing paired origin and client."""
    document = manifest(settings)
    remote_received = False
    try:
        async with db.platform() as tx:
            await tx.execute("SELECT pg_advisory_xact_lock(df.advisory_key('df_pairing'))")
            row = await tx.fetchrow(
                """SELECT state,client_id,zens_url,base_url,web_origin,manifest
                   FROM df.zens_link WHERE id=1"""
            )
            if row is None or row["state"] != "paired" or str(row["client_id"]) != credentials[0]:
                return False
            if (
                row["zens_url"] != settings.zens_url.rstrip("/")
                or row["base_url"] != document["base_url"]
                or row["web_origin"] != document["web_origin"]
            ):
                raise PairingError("origin_changed")
            old = row["manifest"]
            if isinstance(old, str):
                old = json.loads(old)
            if old == document:
                return False
            await _manifest_credential_current(tx, settings, credentials)
            response = await client.request(
                Endpoint.MANIFEST, basic=credentials, body={"manifest": document}
            )
            remote_received = True
            scopes = response.get("scopes")
            if (
                response.get("protocol_version") != PROTOCOL_VERSION
                or response.get("status") != "active"
                or not isinstance(scopes, dict)
            ):
                raise PairingError("invalid_manifest_result")
            requested, allowed = _strings(scopes.get("requested")), _strings(scopes.get("allowed"))
            if set(requested) != set(SCOPES) or not set(requested) <= set(allowed):
                raise PairingError("invalid_manifest_result")
            warnings = tuple(
                w
                for w in _strings(response.get("manifest_warnings", []))
                if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", w)
            )
            try:
                await _manifest_credential_current(tx, settings, credentials)
            except (PairingError, StoreError):
                # A remote mutation may already have committed, never blindly
                # auto-resubmit it on this stale cached authorization.
                raise PairingError("manifest_remote_may_have_succeeded") from None
            await tx.execute(
                """UPDATE df.zens_link SET manifest=$1,scopes_requested=$2,scopes_allowed=$3,
                     manifest_warnings=$4,updated_at=clock_timestamp()
                   WHERE id=1 AND client_id=$5""",
                json.dumps(document),
                list(requested),
                list(allowed),
                list(warnings),
                UUID(credentials[0]),
            )
            return True
    except StoreError:
        if remote_received:
            raise PairingError("manifest_remote_may_have_succeeded") from None
        raise
