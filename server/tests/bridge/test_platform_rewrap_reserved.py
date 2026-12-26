"""Deterministic platform-wrap orchestration using real crypto; not a PG proof."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import cast
from uuid import uuid4

import pytest

from datafoundation.bridge.manifest import SCOPES, manifest
from datafoundation.bridge.paths import AUTHORIZE_PAGE, Endpoint
from datafoundation.bridge.platform_rewrap_reserved import rewrap_platform_reserved
from datafoundation.config import Role, Secret, Settings, load_settings
from datafoundation.store import Database, Row, StoreError, Tx
from datafoundation.store.sealing import Sealed, platform_aad, seal, unseal
from datafoundation.store.tenant_secret_rewrap_reserved import RewrapRefused
from tests.support.env import base_env, random_key
from tests.test_key_epoch_db import _canary, _row

pytestmark = [pytest.mark.asyncio, pytest.mark.security]
_WRAP = frozenset({"kek_id", "wrapped_dek", "dek_nonce"})
_AAD = platform_aad("zens_client_secret", 5)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _same(before: Row, after: Row, allowed: frozenset[str] = frozenset()) -> None:
    _require(
        set(before.keys()) == set(after.keys())
        and all(before[k] == after[k] for k in before.keys() if k not in allowed),
        "unexpected platform stamp mutation",
    )


class Memory:
    def __init__(self) -> None:
        self.current, self.previous = Secret(random_key()), Secret(random_key())
        self.settings = load_settings(
            base_env(
                DF_MASTER_KEY=self.current.reveal(),
                DF_MASTER_KEY_PREVIOUS=self.previous.reveal(),
            ),
            Role.SERVER,
        )
        self.canaries = (_canary(self.previous, 1), _canary(self.current, 2))
        self.rows = [_row("rewrapping", 2, 1, 4, value) for value in self.canaries]
        document = manifest(self.settings)
        now = datetime(2026, 12, 24, tzinfo=UTC)
        self.link: dict[str, object] = {
            "id": 1,
            "state": "paired",
            "client_id": uuid4(),
            "issuer": "zens",
            "protocol_version": "1.0",
            "zens_url": self.settings.zens_url.rstrip("/"),
            "base_url": document["base_url"],
            "web_origin": document["web_origin"],
            "paired_at": now,
            "secret_rotated_at": now,
            "updated_at": now,
            "scopes_allowed": list(SCOPES),
            "scopes_requested": list(SCOPES),
            "endpoints": {
                "token": Endpoint.OAUTH_EXCHANGE.value,
                "jwks": Endpoint.JWKS.value,
                "userinfo": Endpoint.USERINFO.value,
                "authorize_page": AUTHORIZE_PAGE,
            },
            "manifest": document,
        }
        self.envelope: dict[str, object] = {
            "name": "zens_client_secret",
            "alg": "A256GCM",
            "version": 5,
            "updated_at": now,
        }
        self.put(seal(self.previous, b"synthetic-local", _AAD, 1))
        self.lock_available = self.link_available = self.secret_available = True
        self.mode = "normal"
        self.entries = self.updates = self.rollbacks = 0
        self.events: list[str] = []

    def put(self, value: Sealed) -> None:
        self.envelope.update(
            kek_id=value.kek_id,
            wrapped_dek=value.wrapped_dek,
            dek_nonce=value.dek_nonce,
            nonce=value.nonce,
            ciphertext=value.ciphertext,
        )

    def value(self) -> Sealed:
        r = self.envelope
        return Sealed(
            cast(int, r["kek_id"]),
            cast(bytes, r["wrapped_dek"]),
            cast(bytes, r["dek_nonce"]),
            cast(bytes, r["nonce"]),
            cast(bytes, r["ciphertext"]),
        )

    @asynccontextmanager
    async def platform(self) -> AsyncIterator[Tx]:
        self.entries += 1
        before = dict(self.envelope)
        try:
            yield cast(Tx, self)
        except BaseException:
            self.envelope = before
            self.rollbacks += 1
            raise

    async def execute(self, sql: str, *args: object) -> str:
        _require(
            not args
            and sql
            in {
                "SELECT set_config('lock_timeout','2s',true)",
                "SELECT set_config('statement_timeout','5s',true)",
            },
            "unexpected setup",
        )
        return "SELECT 1"

    async def fetch(self, sql: str, *args: object) -> list[Row]:
        _require("FROM df.key_epoch_state" in sql and not args, "unexpected resolver read")
        self.events.append("epoch")
        return self.rows

    async def fetchval(self, sql: str, *args: object) -> object:
        _require(
            not args and sql == "SELECT pg_try_advisory_xact_lock(df.advisory_key('df_pairing'))",
            "wrong advisory lock",
        )
        self.events.append("pair_lock")
        return self.lock_available

    async def fetchrow(self, sql: str, *args: object) -> Row | None:
        if "SELECT * FROM df.zens_link" in sql:
            _require(not args and "id=1 FOR SHARE" in sql, "wrong pair witness lock")
            self.events.append("pair")
            if self.mode == "late_pair" and self.updates:
                return self.link | {"scopes_allowed": ["openid"]}
            return dict(self.link) if self.link_available else None
        if "SELECT * FROM df.platform_secrets" in sql:
            _require(
                not args and "name='zens_client_secret' FOR UPDATE" in sql,
                "wrong secret selector",
            )
            self.events.append("secret")
            return dict(self.envelope) if self.secret_available else None
        self.events.append("cas")
        r = self.envelope
        _require(
            "SET kek_id=$9,wrapped_dek=$10,dek_nonce=$11" in sql
            and "name='zens_client_secret'" in sql
            and "RETURNING *" in sql
            and len(args) == 11
            and args[:8]
            == (
                r["version"],
                r["alg"],
                r["kek_id"],
                r["wrapped_dek"],
                r["dek_nonce"],
                r["nonce"],
                r["ciphertext"],
                r["updated_at"],
            )
            and args[8] == 2,
            "wrong old envelope CAS",
        )
        if self.mode == "stale":
            return None
        if self.mode == "store":
            raise StoreError("synthetic-internal-diagnostic")
        self.updates += 1
        r.update(kek_id=args[8], wrapped_dek=args[9], dek_nonce=args[10])
        if self.mode == "late_epoch":
            self.rows = [_row("verified", 2, 1, 5, value) for value in self.canaries]
        if self.mode == "bad_return":
            return r | {"updated_at": datetime(2026, 12, 25, tzinfo=UTC)}
        return dict(r)

    async def call(self, settings: Settings | None = None) -> str:
        return await rewrap_platform_reserved(cast(Database, self), settings or self.settings)


async def test_wrap_only_actual_crypto_and_pair_stamp_noop() -> None:
    tx = Memory()
    before, link = dict(tx.envelope), dict(tx.link)
    assert await tx.call() == "rewrapped"
    assert tx.events[:4] == ["epoch", "pair_lock", "pair", "secret"]
    _same(before, tx.envelope, _WRAP)
    _same(link, tx.link)
    _require(unseal(tx.current, tx.value(), _AAD) == b"synthetic-local", "wrong synthetic value")
    assert await tx.call() == "already_current" and tx.updates == 1
    _same(link, tx.link)


async def test_current_noop_checks_wrapper_only() -> None:
    tx = Memory()
    current = seal(tx.current, b"synthetic", _AAD, 2)
    tx.put(replace(current, ciphertext=bytes(len(current.ciphertext))))
    before = dict(tx.envelope)
    assert await tx.call() == "already_current" and tx.updates == 0
    _same(before, tx.envelope)
    tx.put(seal(tx.previous, b"synthetic", _AAD, 2))
    with pytest.raises(RewrapRefused):
        await tx.call()
    assert tx.updates == 0


@pytest.mark.parametrize(
    "kind",
    [
        "busy",
        "missing_link",
        "unpaired",
        "disabled",
        "bad_scope",
        "wrong_origin",
        "unknown_manifest",
        "missing_secret",
        "canary",
        "unknown_epoch",
        "wrong_aad",
        "mixed_key",
        "legacy",
        "standby",
    ],
)
async def test_refuse_unproved_platform_authority(kind: str) -> None:
    tx = Memory()
    if kind == "busy":
        tx.lock_available = False
    elif kind == "missing_link":
        tx.link_available = False
    elif kind in {"unpaired", "disabled"}:
        tx.link["state"] = kind
    elif kind == "bad_scope":
        tx.link["scopes_allowed"] = []
    elif kind == "wrong_origin":
        tx.link["web_origin"] = "https://different.example.test"
    elif kind == "unknown_manifest":
        tx.link["manifest"] = {}
    elif kind == "missing_secret":
        tx.secret_available = False
    elif kind == "canary":
        tx.envelope["name"] = "master_key_canary"
    elif kind == "unknown_epoch":
        tx.put(seal(tx.current, b"synthetic", _AAD, 9))
    elif kind == "wrong_aad":
        tx.put(seal(tx.previous, b"synthetic", b"wrong", 1))
    elif kind == "mixed_key":
        tx.put(seal(tx.current, b"synthetic", _AAD, 1))
    elif kind == "legacy":
        tx.rows = [_row("legacy_unverified", None, None, 1, tx.canaries[0])]
    elif kind == "standby":
        tx.rows = [_row("prepared", 1, 2, 3, v) for v in tx.canaries]
    before, link = dict(tx.envelope), dict(tx.link)
    with pytest.raises(RewrapRefused, match="^credential_rewrap_unavailable$"):
        await tx.call()
    assert tx.updates == 0 and tx.rollbacks == 1
    _same(before, tx.envelope)
    _same(link, tx.link)


@pytest.mark.parametrize("mode", ["stale", "store", "late_epoch", "late_pair", "bad_return"])
async def test_cas_or_late_stamp_failure_rolls_back(mode: str) -> None:
    tx = Memory()
    tx.mode = mode
    before, link = dict(tx.envelope), dict(tx.link)
    with pytest.raises(RewrapRefused, match="^credential_rewrap_unavailable$"):
        await tx.call()
    _same(before, tx.envelope)
    _same(link, tx.link)
    assert tx.rollbacks == 1


async def test_no_wrong_role_or_missing_previous() -> None:
    tx = Memory()
    for settings in (
        replace(tx.settings, role=Role.WORKER),
        replace(tx.settings, values=dict(tx.settings.values) | {"DF_MASTER_KEY_PREVIOUS": None}),
    ):
        with pytest.raises(RewrapRefused):
            await tx.call(settings)
    assert tx.entries == 0
