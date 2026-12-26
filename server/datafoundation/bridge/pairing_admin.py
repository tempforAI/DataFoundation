"""Offline administrator pairing lifecycle. Never contacts arbitrary origins."""

from __future__ import annotations

import base64
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import httpx

from datafoundation.bridge.client import BridgeError
from datafoundation.bridge.paired_sso import PairedSsoError, _unseal, load_paired_sso
from datafoundation.bridge.paths import Endpoint
from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Settings
from datafoundation.store import Database, StoreError, Tx
from datafoundation.store.key_epoch_db import load_db_keyring, seal_for_write
from datafoundation.store.sealing import MasterKeyMismatch, platform_aad
from datafoundation.tenancy.provision import suspend_tenant


class PairAdminError(Exception):
    """Sanitized administrative outcome."""


async def _replace(tx: Tx, settings: Settings, plaintext: bytes, version: int) -> None:
    try:
        sealed = await seal_for_write(
            tx,
            settings.master_key,
            plaintext,
            platform_aad("zens_client_secret", version),
            previous=settings.master_key_previous,
        )
    except MasterKeyMismatch:
        raise PairAdminError("master_key_mismatch") from None
    changed = await tx.execute(
        """UPDATE df.platform_secrets SET version=$1,kek_id=$2,wrapped_dek=$3,
             dek_nonce=$4,nonce=$5,ciphertext=$6,updated_at=clock_timestamp()
           WHERE name='zens_client_secret'""",
        version,
        sealed.kek_id,
        sealed.wrapped_dek,
        sealed.dek_nonce,
        sealed.nonce,
        sealed.ciphertext,
    )
    if changed != "UPDATE 1":
        raise PairAdminError("credential_missing")


def _new_secret(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"zcs_[A-Za-z0-9_-]{43}", value):
        raise PairAdminError("invalid_rotation_result")
    decoded = base64.urlsafe_b64decode(value[4:] + "=")
    if len(decoded) != 32 or base64.urlsafe_b64encode(decoded).decode().rstrip("=") != value[4:]:
        raise PairAdminError("invalid_rotation_result")
    return value


async def rotate_pairing_secret(
    db: Database, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None
) -> datetime:
    """Perform exactly one remote rotation; seal new credential before reporting success.

    A post-exchange local failure is ambiguous; caller must not auto-retry. The running
    login context observes secret version change and fails closed until reloaded.
    """
    paired = await load_paired_sso(db, settings, transport=transport)
    if paired is None:
        raise PairAdminError("not_paired")
    remote_received = False
    try:
        try:
            async with db.platform() as tx:
                await tx.execute("SELECT pg_advisory_xact_lock(df.advisory_key('df_pairing'))")
                link = await tx.fetchrow(
                    """SELECT state,client_id,zens_url,base_url,web_origin FROM df.zens_link
                       WHERE id=1 FOR UPDATE"""
                )
                key = await tx.fetchrow(
                    """SELECT version,kek_id,wrapped_dek,dek_nonce,nonce,ciphertext
                       FROM df.platform_secrets WHERE name='zens_client_secret' FOR UPDATE"""
                )
                if (
                    link is None
                    or key is None
                    or link["state"] != "paired"
                    or str(link["client_id"]) != paired.credentials[0]
                    or link["zens_url"] != settings.zens_url.rstrip("/")
                    or link["base_url"] != str(settings.callback_url).rstrip("/")
                    or link["web_origin"] != str(settings.public_url).rstrip("/")
                ):
                    raise PairAdminError("pairing_changed")
                try:
                    ring = await load_db_keyring(
                        tx, settings.master_key, settings.master_key_previous, for_write=True
                    )
                    if not hmac.compare_digest(_unseal(ring, key), paired.credentials[1]):
                        raise PairAdminError("pairing_changed")
                except (MasterKeyMismatch, PairedSsoError):
                    raise PairAdminError("master_key_mismatch") from None
                value = await paired.client.request(
                    Endpoint.ROTATE_CREDENTIAL, basic=paired.credentials
                )
                remote_received = True
                new = _new_secret(value.get("client_secret"))
                if hmac.compare_digest(new, paired.credentials[1]):
                    raise PairAdminError("invalid_rotation_result")
                expires_raw = value.get("previous_valid_until")
                if not isinstance(expires_raw, str):
                    raise PairAdminError("invalid_rotation_result")
                try:
                    expires = datetime.fromisoformat(expires_raw)
                except ValueError:
                    raise PairAdminError("invalid_rotation_result") from None
                if expires.tzinfo is None or expires <= SYSTEM_CLOCK.now():
                    raise PairAdminError("invalid_rotation_result")
                await _replace(tx, settings, new.encode(), int(key["version"]) + 1)
                await tx.execute(
                    "UPDATE df.zens_link SET secret_rotated_at=clock_timestamp() WHERE id=1"
                )
                return expires
        except BridgeError as exc:
            if exc.code == "transport_failure":
                raise PairAdminError("rotation_remote_may_have_succeeded") from None
            raise
        except (PairAdminError, StoreError):
            if remote_received:
                raise PairAdminError("rotation_remote_may_have_succeeded") from None
            raise
    finally:
        await paired.aclose()


@dataclass(frozen=True)
class ResetResult:
    changed: bool
    tenants_suspended: int


async def reset_pairing(db: Database, settings: Settings) -> ResetResult:
    """Clear only pairing state, transient login/JWKS and invalidate sessions.

    platform_secrets intentionally has no runtime DELETE grant. Replacing the old
    ciphertext by a sealed random tombstone destroys the usable credential without
    increasing the database role's privileges. Business data is never deleted.
    """
    async with db.platform() as tx:
        await tx.execute("SELECT pg_advisory_xact_lock(df.advisory_key('df_pairing'))")
        row = await tx.fetchrow("SELECT state FROM df.zens_link WHERE id=1 FOR UPDATE")
        changed = row is not None and row["state"] != "unpaired"
        if changed:
            key_version = await tx.fetchval(
                "SELECT version FROM df.platform_secrets WHERE name='zens_client_secret'"
            )
            if key_version is not None:
                await _replace(tx, settings, secrets.token_bytes(32), int(key_version) + 1)
            await tx.execute(
                """UPDATE df.zens_link SET state='unpaired',client_id=NULL,issuer=NULL,
                     protocol_version=NULL,endpoints=NULL,timezone=NULL,paired_at=NULL,
                     scopes_requested='{}',scopes_allowed='{}',last_error_code='',
                     last_error_detail=NULL,updated_at=clock_timestamp()
                   WHERE id=1"""
            )
        await tx.execute("DELETE FROM df.zens_jwks_keys")
        await tx.execute("DELETE FROM df.sso_login_states")
        tenants = await tx.fetch("SELECT id,status FROM df.list_tenants()")
        # Keep the pairing lock until local tenant revocation completes, so a fresh
        # pair cannot provision a tenant midway through reset. Admin pool requires >=2
        # connections because tenant RLS transactions use a separate connection.
        count = 0
        for row in tenants:
            tenant: UUID = row["id"]
            async with db.in_tenant(tenant) as tenant_tx:
                await tenant_tx.execute(
                    "UPDATE df.zens_installations SET status='revoked' WHERE tenant_id=$1", tenant
                )
            if row["status"] == "active":
                await suspend_tenant(db, tenant, "installation_revoked", SYSTEM_CLOCK)
                count += 1
        return ResetResult(changed, count)
