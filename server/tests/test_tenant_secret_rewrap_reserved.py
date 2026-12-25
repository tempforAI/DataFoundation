"""Unexecuted reserved component tests; synthetic inputs only.

These are not evidence of actual PostgreSQL lock/RLS/trigger behavior or of
rotation completion. The actual live gate is separately required.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

import pytest

from datafoundation.config import Secret
from datafoundation.store import Database, Row, Tx
from datafoundation.store.sealing import Sealed, seal, unseal
from datafoundation.store.tenant_secret_rewrap_reserved import (
    OwnerKind,
    ReservedEnvelope,
    ReservedLease,
    RewrapRefused,
    rewrap_one_reserved,
)
from tests.support.env import random_key
from tests.test_key_epoch_db import _canary, _row


class Memory:
    """Record only fixed operation classes, not bind values or ciphertext."""

    def __init__(self, kind: OwnerKind = "source_credential") -> None:
        self.current, self.previous = Secret(random_key()), Secret(random_key())
        self.item = ReservedEnvelope(uuid4(), uuid4(), kind, uuid4(), 3)
        self.lease = ReservedLease(uuid4(), "synthetic-worker:1", 1)
        self.canaries = (_canary(self.previous, 1), _canary(self.current, 2))
        self.rows = [_row("rewrapping", 2, 1, 4, v) for v in self.canaries]
        self.tenant_active = self.owner_valid = self.lease_valid = True
        self.cas_valid = True
        self.flip_after_update = False
        self.lease_reads = 0
        self.expire_on_recheck = False
        self.events: list[str] = []
        self.updates = 0
        self.rollbacks = 0
        now = datetime(2026, 12, 24, tzinfo=UTC)
        self.envelope: dict[str, Any] = {
            "id": self.item.secret_id,
            "tenant_id": self.item.tenant,
            "owner_kind": self.item.owner_kind,
            "owner_id": self.item.owner_id,
            "version": self.item.version,
            "alg": "A256GCM",
            "created_at": now,
            "updated_at": now,
        }
        self.put(seal(self.previous, b"synthetic-local", self.aad, 1))

    @property
    def aad(self) -> bytes:
        return f"{self.item.tenant}|{self.item.owner_id}|{self.item.version}".encode()

    def put(self, value: Sealed) -> None:
        self.envelope.update(
            kek_id=value.kek_id,
            wrapped_dek=value.wrapped_dek,
            dek_nonce=value.dek_nonce,
            nonce=value.nonce,
            ciphertext=value.ciphertext,
        )

    def sealed(self) -> Sealed:
        r = self.envelope
        return Sealed(r["kek_id"], r["wrapped_dek"], r["dek_nonce"], r["nonce"], r["ciphertext"])

    @asynccontextmanager
    async def in_tenant(self, tenant: object) -> AsyncIterator[Tx]:
        assert tenant == self.item.tenant
        old = dict(self.envelope)
        try:
            yield cast(Tx, self)
        except BaseException:
            self.envelope = old
            self.rollbacks += 1
            raise

    async def execute(self, sql: str, *args: object) -> str:
        assert (
            sql
            in (
                "SELECT set_config('lock_timeout','2s',true)",
                "SELECT set_config('statement_timeout','5s',true)",
            )
            and not args
        )
        return "SELECT 1"

    async def fetch(self, sql: str, *args: object) -> list[Row]:
        assert "FROM df.key_epoch_state" in sql and not args
        self.events.append("epoch")
        return self.rows

    async def fetchval(self, sql: str, *args: object) -> object:
        assert "FOR SHARE" in sql
        if "FROM df.df_jobs" in sql:
            self.events.append("lease")
            self.lease_reads += 1
            assert args == (
                self.item.tenant,
                self.lease.job_id,
                self.lease.locked_by,
                self.lease.attempts,
                f"rewrap:2:{self.item.tenant}",
            )
            return (
                self.lease.job_id
                if self.lease_valid and not (self.expire_on_recheck and self.lease_reads > 1)
                else None
            )
        if "FROM df.tenants" in sql:
            self.events.append("tenant")
            assert args == (self.item.tenant,) and "status='active'" in sql
            return self.item.tenant if self.tenant_active else None
        self.events.append("owner")
        if self.item.owner_kind == "source_credential":
            assert "FROM df.sources" in sql and "credential_version" in sql
            assert args == (self.item.tenant, self.item.owner_id, self.item.version)
        else:
            assert "FROM df.action_runs" in sql and "params_secret_id" in sql
            assert args == (
                self.item.tenant,
                self.item.owner_id,
                self.item.version,
                self.item.secret_id,
            )
        return self.item.owner_id if self.owner_valid else None

    async def fetchrow(self, sql: str, *args: Any) -> Row | None:
        identity = (
            self.item.tenant,
            self.item.secret_id,
            self.item.owner_kind,
            self.item.owner_id,
            self.item.version,
        )
        if "SELECT id,tenant_id" in sql:
            assert "FOR UPDATE" in sql and args == identity
            self.events.append("lock_envelope")
            return dict(self.envelope)
        assert "UPDATE df.sealed_secrets SET kek_id=$6,wrapped_dek=$7,dek_nonce=$8" in sql
        assert args[:5] == identity
        self.events.append("cas")
        r = self.envelope
        assert args[8:] == (
            r["kek_id"],
            r["wrapped_dek"],
            r["dek_nonce"],
            r["nonce"],
            r["ciphertext"],
            r["created_at"],
            r["updated_at"],
        )
        if not self.cas_valid:
            return None
        self.updates += 1
        self.envelope.update(kek_id=args[5], wrapped_dek=args[6], dek_nonce=args[7])
        if self.flip_after_update:
            self.rows = [_row("verified", 2, 1, 5, v) for v in self.canaries]
        return dict(self.envelope)

    async def call(self, item: ReservedEnvelope | None = None) -> str:
        return await rewrap_one_reserved(
            cast(Database, self),
            self.current,
            self.previous,
            item or self.item,
            self.lease,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["source_credential", "action_params"])
async def test_rewrap_preserves_payload_and_actual_current_noop(kind: OwnerKind) -> None:
    fixture = Memory(kind)
    old = dict(fixture.envelope)
    assert await fixture.call() == "rewrapped"
    assert fixture.events[:5] == ["epoch", "lease", "tenant", "owner", "lock_envelope"]
    assert fixture.envelope["kek_id"] == 2
    assert fixture.updates == 1
    assert all(
        fixture.envelope[k] == old[k]
        for k in old
        if k not in {"kek_id", "wrapped_dek", "dek_nonce"}
    )
    # Test-only verification using synthetic plaintext; product never opens it.
    assert unseal(fixture.current, fixture.sealed(), fixture.aad) == b"synthetic-local"
    assert await fixture.call() == "already_current" and fixture.updates == 1


@pytest.mark.asyncio
async def test_current_noop_authenticates_envelope_not_business_payload() -> None:
    fixture = Memory()
    value = seal(fixture.current, b"synthetic-local", fixture.aad, 2)
    # Deliberately broken payload tag with genuine authenticated DEK wrapper.
    fixture.put(replace(value, ciphertext=bytes(len(value.ciphertext))))
    assert await fixture.call() == "already_current"
    assert fixture.updates == 0
    # A row claiming active epoch but wrapped with the other key is no proof.
    fixture.put(seal(fixture.previous, b"synthetic-local", fixture.aad, 2))
    with pytest.raises(RewrapRefused, match="credential_rewrap_unavailable"):
        await fixture.call()
    assert fixture.updates == 0


@pytest.mark.asyncio
async def test_old_wrap_wrong_aad_mixed_unknown_and_cas_rejected() -> None:
    fixture = Memory()
    for value in (
        seal(fixture.previous, b"synthetic-local", b"wrong-aad", 1),
        seal(fixture.current, b"synthetic-local", fixture.aad, 1),
        seal(fixture.current, b"synthetic-local", fixture.aad, 9),
    ):
        fixture.put(value)
        before = dict(fixture.envelope)
        with pytest.raises(RewrapRefused):
            await fixture.call()
        assert fixture.envelope == before and fixture.updates == 0
    fixture.put(seal(fixture.previous, b"synthetic-local", fixture.aad, 1))
    fixture.cas_valid = False
    before = dict(fixture.envelope)
    with pytest.raises(RewrapRefused):
        await fixture.call()
    assert fixture.envelope == before and fixture.updates == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", ["lease", "lease_expired", "tenant", "owner", "legacy", "standby", "lake", "unknown"]
)
async def test_unproved_authority_is_refused(reason: str) -> None:
    fixture = Memory()
    item = fixture.item
    if reason == "lease":
        fixture.lease_valid = False
    elif reason == "lease_expired":
        fixture.expire_on_recheck = True
    elif reason == "tenant":
        fixture.tenant_active = False
    elif reason == "owner":
        fixture.owner_valid = False
    elif reason == "legacy":
        fixture.rows = [_row("legacy_unverified", None, None, 1, fixture.canaries[0])]
    elif reason == "standby":
        fixture.rows = [_row("prepared", 1, 2, 3, c) for c in fixture.canaries]
    elif reason == "lake":
        item = replace(item, owner_kind=cast(OwnerKind, "lake_catalog_password"))
    else:
        item = replace(item, owner_kind=cast(OwnerKind, "unknown"))
    with pytest.raises(RewrapRefused):
        await fixture.call(item)
    assert fixture.updates == 0
    if reason in {"lake", "unknown"}:
        assert fixture.events == []


@pytest.mark.asyncio
async def test_post_cas_phase_change_rolls_back_the_single_transaction() -> None:
    fixture = Memory()
    before = dict(fixture.envelope)
    fixture.flip_after_update = True
    with pytest.raises(RewrapRefused):
        await fixture.call()
    assert fixture.updates == 1 and fixture.rollbacks == 1
    assert fixture.envelope == before
