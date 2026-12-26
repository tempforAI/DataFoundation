"""Reserved platform client-secret DEK maintenance; not wired to startup or CLI."""

from __future__ import annotations

from datetime import datetime

from datafoundation.bridge.manifest import EXTENSION_KEY, PROTOCOL_VERSION
from datafoundation.bridge.paired_auth import PairedSsoError, _object
from datafoundation.bridge.paths import AUTHORIZE_PAGE, Endpoint
from datafoundation.config import Role, Secret, Settings
from datafoundation.store import Database, Row, StoreError, Tx
from datafoundation.store.sealing import DecryptError, MasterKeyMismatch, Sealed, platform_aad
from datafoundation.store.tenant_secret_rewrap_reserved import (
    Result,
    RewrapRefused,
    _current_wrapper,
    _ring,
    _same_epoch,
    _valid_id,
)

_NAME = "zens_client_secret"
_WRAP = frozenset({"kek_id", "wrapped_dek", "dek_nonce"})


def _paired(row: Row, settings: Settings) -> None:
    """Local metadata witness only; no credential decryption or remote authority."""
    public = str(settings.public_url).rstrip("/")
    callback = str(settings.callback_url).rstrip("/")
    scopes = row["scopes_allowed"]
    if (
        row["id"] != 1
        or row["state"] != "paired"
        or not _valid_id(row["client_id"])
        or row["issuer"] != "zens"
        or row["protocol_version"] != PROTOCOL_VERSION
        or not isinstance(row["paired_at"], datetime)
        or row["paired_at"].tzinfo is None
        or row["zens_url"] != settings.zens_url.rstrip("/")
        or row["base_url"] != callback
        or row["web_origin"] != public
        or not isinstance(scopes, list)
        or not all(isinstance(x, str) for x in scopes)
        or "openid" not in scopes
    ):
        raise RewrapRefused()
    endpoints = _object(row["endpoints"])
    advertised = _object(row["manifest"])
    sso = _object(advertised.get("sso"))
    redirects = sso.get("redirect_uris")
    if (
        any(
            endpoints.get(field) != value
            for field, value in {
                "token": Endpoint.OAUTH_EXCHANGE.value,
                "jwks": Endpoint.JWKS.value,
                "userinfo": Endpoint.USERINFO.value,
                "authorize_page": AUTHORIZE_PAGE,
            }.items()
        )
        or advertised.get("key") != EXTENSION_KEY
        or advertised.get("base_url") != callback
        or advertised.get("web_origin") != public
        or not isinstance(redirects, list)
        or public + "/sso/callback" not in redirects
        or sso.get("initiate_login_uri") != public + "/sso/initiate"
    ):
        raise RewrapRefused()


def _envelope(row: Row) -> tuple[int, Sealed]:
    version, epoch = row["version"], row["kek_id"]
    wrapped, dn, nonce, payload = (
        row["wrapped_dek"],
        row["dek_nonce"],
        row["nonce"],
        row["ciphertext"],
    )
    if (
        row["name"] != _NAME
        or row["alg"] != "A256GCM"
        or type(version) is not int
        or not 1 <= version < 2**31
        or type(epoch) is not int
        or not 1 <= epoch < 2**31
        or not isinstance(row["updated_at"], datetime)
        or row["updated_at"].tzinfo is None
        or type(wrapped) is not bytes
        or len(wrapped) != 48
        or type(dn) is not bytes
        or len(dn) != 12
        or type(nonce) is not bytes
        or len(nonce) != 12
        or type(payload) is not bytes
        or not 17 <= len(payload) <= 65536
    ):
        raise RewrapRefused()
    return version, Sealed(epoch, wrapped, dn, nonce, payload)


async def _same_pair(tx: Tx, link: Row, settings: Settings) -> None:
    latest = await tx.fetchrow("SELECT * FROM df.zens_link WHERE id=1 FOR SHARE")
    if latest is None or dict(latest.items()) != dict(link.items()):
        raise RewrapRefused()
    _paired(latest, settings)


async def _one(
    tx: Tx,
    settings: Settings,
    current: Secret,
    previous: Secret,
) -> Result:
    await tx.execute("SELECT set_config('lock_timeout','2s',true)")
    await tx.execute("SELECT set_config('statement_timeout','5s',true)")
    initial = await _ring(tx, current, previous)
    # Same xact advisory domain and lock order as pairing/reset/rotation.
    # Busy means refusal, not a wait across existing remote operations.
    if (
        await tx.fetchval("SELECT pg_try_advisory_xact_lock(df.advisory_key('df_pairing'))")
        is not True
    ):
        raise RewrapRefused()
    link = await tx.fetchrow("SELECT * FROM df.zens_link WHERE id=1 FOR SHARE")
    if link is None:
        raise RewrapRefused()
    _paired(link, settings)
    row = await tx.fetchrow(
        "SELECT * FROM df.platform_secrets WHERE name='zens_client_secret' FOR UPDATE"
    )
    if row is None:
        raise RewrapRefused()
    version, old = _envelope(row)
    aad = platform_aad(_NAME, version)
    await _same_epoch(tx, current, previous, initial)
    if old.kek_id == initial.state.active:
        _current_wrapper(initial, old, aad)
        await _same_epoch(tx, current, previous, initial)
        await _same_pair(tx, link, settings)
        return "already_current"
    if old.kek_id != initial.previous_epoch:
        raise RewrapRefused()
    new = initial.rewrap_to_active(old, aad)
    if (
        new.kek_id != initial.state.active
        or new.nonce != old.nonce
        or new.ciphertext != old.ciphertext
    ):
        raise RewrapRefused()
    changed = await tx.fetchrow(
        """UPDATE df.platform_secrets SET kek_id=$9,wrapped_dek=$10,dek_nonce=$11
           WHERE name='zens_client_secret' AND version=$1 AND alg=$2
             AND kek_id=$3 AND wrapped_dek=$4 AND dek_nonce=$5 AND nonce=$6
             AND ciphertext=$7 AND updated_at=$8 RETURNING *""",
        version,
        row["alg"],
        old.kek_id,
        old.wrapped_dek,
        old.dek_nonce,
        old.nonce,
        old.ciphertext,
        row["updated_at"],
        new.kek_id,
        new.wrapped_dek,
        new.dek_nonce,
    )
    if (
        changed is None
        or set(row.keys()) != set(changed.keys())
        or changed["kek_id"] != new.kek_id
        or changed["wrapped_dek"] != new.wrapped_dek
        or changed["dek_nonce"] != new.dek_nonce
        or any(changed[k] != row[k] for k in row.keys() if k not in _WRAP)
    ):
        raise RewrapRefused()
    # Actual 0018 fence holds epoch-state share lock through commit.
    await _same_epoch(tx, current, previous, initial)
    await _same_pair(tx, link, settings)
    return "rewrapped"


async def rewrap_platform_reserved(db: Database, settings: Settings) -> Result:
    """Only the fixed paired client row; no tenant lease, no legacy canary mutation.

    This component is deliberately not registered. A future trusted server
    startup coordinator requires separate authorization, rollout and inventory proof.
    """
    try:
        if not isinstance(settings, Settings) or settings.role != Role.SERVER:
            raise RewrapRefused()
        current, previous = settings.master_key, settings.master_key_previous
        if not isinstance(current, Secret) or not isinstance(previous, Secret):
            raise RewrapRefused()
        async with db.platform() as tx:
            return await _one(tx, settings, current, previous)
    except (
        StoreError,
        DecryptError,
        MasterKeyMismatch,
        PairedSsoError,
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
    ):
        raise RewrapRefused() from None
