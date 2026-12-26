"""Real identity/epoch crypto through a deterministic transaction boundary.

These tests cover orchestration and rollback intent, not PostgreSQL RLS, locks,
transaction concurrency or the database trigger. The actual live test is separate.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import cast
from uuid import UUID, uuid4

import pytest

from datafoundation.config import Secret
from datafoundation.connect.master_sync.mapping import DeletePolicy, mapping_document
from datafoundation.connect.master_sync.material import (
    _aad,
    load_material,
    open_identity,
    seal_identity,
)
from datafoundation.connect.master_sync.planner import build_plan
from datafoundation.connect.master_sync.rewrap_reserved import (
    ReservedIdentity,
    rewrap_identity_reserved,
)
from datafoundation.store import Database, Row, StoreError, Tx
from datafoundation.store.key_epoch import EpochCanary, EpochState, resolve_keyring
from datafoundation.store.sealing import Sealed, seal
from datafoundation.store.tenant_secret_rewrap_reserved import ReservedLease, RewrapRefused
from tests.connect.master_sync.test_master_sync import CTX, VM
from tests.support.env import random_key
from tests.test_key_epoch_db import _canary, _row

pytestmark = [pytest.mark.asyncio, pytest.mark.security]

_WRAP = frozenset(
    {
        "identity_material_kek_id",
        "identity_material_wrapped_dek",
        "identity_material_dek_nonce",
    }
)
_MATERIAL = (
    "version",
    "source_dataset_id",
    "config_digest",
    "run_id",
    "job_id",
    "kek_id",
    "wrapped_dek",
    "dek_nonce",
    "nonce",
    "ciphertext",
)


def _require(condition: bool, description: str) -> None:
    # Keep raw bind values, keys and opaque envelope bytes out of test failures.
    if not condition:
        raise AssertionError(description)


class IdentityTx:
    def __init__(self) -> None:
        self.current, self.previous = Secret(random_key()), Secret(random_key())
        self.canaries = (_canary(self.previous, 1), _canary(self.current, 2))
        self.rows = [_row("rewrapping", 2, 1, 4, v) for v in self.canaries]
        self.spec = replace(VM.spec, delete_policy=DeletePolicy("mark", "name", "x"))
        self.validated = replace(VM, spec=self.spec)
        self.mapping: dict[str, object] = mapping_document(self.spec) | {
            "id": self.spec.id,
            "tenant_id": self.spec.tenant_id,
            "key": self.spec.key,
            "name": self.spec.name,
            "owner_id": self.spec.owner_id,
            "enabled": True,
            "source_dataset_id": self.spec.source_dataset_id,
            "object_type": self.spec.object_type,
        }
        self.origin_run, self.origin_job = uuid4(), uuid4()
        old_ring = resolve_keyring(
            EpochState("stable", 1, None, 2),
            {1: EpochCanary(1, 1, self.canaries[0])},
            self.previous,
        )
        plan = build_plan(self.validated, [{"code": "synthetic-local", "name": "N"}], CTX, {})
        prepared = plan.rows[0]
        material = seal_identity(old_ring, self.spec, prepared, self.origin_run, self.origin_job)
        self.item = ReservedIdentity(self.spec.tenant_id, self.spec.id, prepared.identity_digest)
        self.lease = ReservedLease(uuid4(), "synthetic-rewrap:1", 1)
        self.state: dict[str, object] = {
            "tenant_id": self.item.tenant,
            "master_sync_id": self.item.mapping_id,
            "identity_digest": self.item.digest,
            "payload_digest": prepared.payload_digest,
            "record_id": uuid4(),
            "last_written_at": datetime(2026, 12, 24, tzinfo=UTC),
            "marked_deleted": False,
            "missing_since": None,
        }
        self.state.update(
            {
                "identity_material_" + field: value
                for field, value in zip(_MATERIAL, material.sql_values(), strict=True)
            }
        )
        self.tenant_active = self.mapping_exists = self.state_exists = self.origin_exists = True
        self.lease_fail_at: int | None = None
        self.cas_mode = "normal"
        self.epoch_flip_after_cas = False
        self.events: list[str] = []
        self.lease_reads = self.updates = self.rollbacks = self.entries = 0

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Tx]:
        _require(tenant == self.item.tenant, "unexpected transaction tenant")
        before = dict(self.state)
        self.entries += 1
        try:
            yield cast(Tx, self)
        except BaseException:
            self.state = before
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
            "unexpected transaction setup",
        )
        return "SELECT 1"

    async def fetch(self, sql: str, *args: object) -> list[Row]:
        _require("FROM df.key_epoch_state" in sql and not args, "unexpected epoch query")
        self.events.append("epoch")
        return self.rows

    async def fetchval(self, sql: str, *args: object) -> object:
        _require("FOR SHARE" in sql, "missing read lock")
        if "FROM df.df_jobs" in sql:
            self.events.append("lease")
            self.lease_reads += 1
            _require(
                args
                == (
                    self.item.tenant,
                    self.lease.job_id,
                    self.lease.locked_by,
                    self.lease.attempts,
                    f"rewrap:2:{self.item.tenant}",
                )
                and all(
                    part in sql
                    for part in (
                        "kind='credential_rewrap'",
                        "status='running'",
                        "locked_until>=clock_timestamp()",
                    )
                ),
                "wrong maintenance lease binding",
            )
            return self.lease.job_id if self.lease_reads != self.lease_fail_at else None
        if "FROM df.tenants" in sql:
            self.events.append("tenant")
            _require(
                args == (self.item.tenant,) and "status='active'" in sql, "wrong active tenant"
            )
            return self.item.tenant if self.tenant_active else None
        self.events.append("origin")
        _require(
            "FROM df.master_sync_runs r JOIN df.df_jobs j" in sql
            and args
            == (
                self.item.tenant,
                self.item.mapping_id,
                self.origin_run,
                self.origin_job,
                str(self.origin_run),
                f"master_sync:{self.item.mapping_id}:{self.origin_run}",
            )
            and all(
                part in sql
                for part in (
                    "j.tenant_id=r.tenant_id",
                    "j.kind='master_sync'",
                    "j.target_id=$2",
                    "r.status IN ('succeeded','failed','canceled')",
                    "j.status IN ('done','failed','canceled')",
                    "j.payload->>'run_id'=$5",
                    "j.idempotency_key=$6",
                    "FOR SHARE OF r,j",
                )
            ),
            "wrong retained origin binding",
        )
        return self.origin_run if self.origin_exists else None

    async def fetchrow(self, sql: str, *args: object) -> Row | None:
        identity = (self.item.tenant, self.item.mapping_id, self.item.digest)
        if "SELECT * FROM df.master_syncs" in sql:
            self.events.append("mapping")
            _require(args == identity[:2] and "FOR SHARE" in sql, "wrong mapping lock")
            return dict(self.mapping) if self.mapping_exists else None
        if "SELECT * FROM df.master_sync_state" in sql:
            self.events.append("state")
            _require(args == identity and "FOR UPDATE" in sql, "wrong envelope lock")
            return dict(self.state) if self.state_exists else None
        self.events.append("cas")
        r = self.state
        expected = tuple(r["identity_material_" + field] for field in _MATERIAL)
        _require(
            "UPDATE df.master_sync_state SET identity_material_kek_id=$12" in sql
            and "identity_material_wrapped_dek=$13,identity_material_dek_nonce=$14" in sql
            and args[:11] == (*identity, *expected[:8])
            and args[14:] == expected[8:]
            and len(args) == 16
            and args[11] == 2
            and "RETURNING *" in sql,
            "wrong wrap-only CAS binding",
        )
        if self.cas_mode == "stale":
            return None
        if self.cas_mode == "store":
            raise StoreError("synthetic-private-diagnostic")
        self.updates += 1
        for field, value in zip(_MATERIAL[5:8], args[11:14], strict=True):
            r["identity_material_" + field] = value
        if self.epoch_flip_after_cas:
            self.rows = [_row("verified", 2, 1, 5, v) for v in self.canaries]
        if self.cas_mode == "missing_field":
            return {k: v for k, v in r.items() if k != "payload_digest"}
        if self.cas_mode == "business_changed":
            r["last_written_at"] = datetime(2026, 12, 25, tzinfo=UTC)
        if self.cas_mode == "wrap_changed":
            r["identity_material_kek_id"] = 1
        return dict(r)

    async def call(
        self, item: ReservedIdentity | None = None, lease: ReservedLease | None = None
    ) -> str:
        return await rewrap_identity_reserved(
            cast(Database, self),
            self.current,
            self.previous,
            item or self.item,
            lease or self.lease,
        )

    def replace_envelope(self, value: Sealed) -> None:
        self.state.update(
            {
                "identity_material_" + field: part
                for field, part in zip(
                    _MATERIAL[5:],
                    (
                        value.kek_id,
                        value.wrapped_dek,
                        value.dek_nonce,
                        value.nonce,
                        value.ciphertext,
                    ),
                    strict=True,
                )
            }
        )


def _unchanged(before: Row, after: Row, excluded: frozenset[str] = frozenset()) -> None:
    _require(
        before.keys() == after.keys()
        and all(before[k] == after[k] for k in before.keys() if k not in excluded),
        "unexpected identity state mutation",
    )


async def test_actual_crypto_wrap_only_and_noop() -> None:
    tx = IdentityTx()
    before = dict(tx.state)
    assert await tx.call() == "rewrapped"
    assert tx.events[:6] == ["epoch", "lease", "tenant", "mapping", "state", "origin"]
    _unchanged(before, tx.state, _WRAP)
    assert tx.state["identity_material_kek_id"] == 2 and tx.updates == 1
    ring = resolve_keyring(
        EpochState("rewrapping", 2, 1, 4),
        {1: EpochCanary(1, 1, tx.canaries[0]), 2: EpochCanary(2, 1, tx.canaries[1])},
        tx.current,
        tx.previous,
    )
    data = open_identity(ring, tx.spec, load_material(tx.state), tx.item.digest)
    _require(data == {"code": "synthetic-local"}, "synthetic retained identity changed")
    current = dict(tx.state)
    assert await tx.call() == "already_current" and tx.updates == 1
    _unchanged(current, tx.state)


async def test_current_noop_authenticates_only_wrapper() -> None:
    tx = IdentityTx()
    aad = _aad(load_material(tx.state).binding)
    current = seal(tx.current, b"synthetic", aad, 2)
    tx.replace_envelope(replace(current, ciphertext=bytes(len(current.ciphertext))))
    before = dict(tx.state)
    assert await tx.call() == "already_current" and tx.updates == 0
    _unchanged(before, tx.state)
    tx.replace_envelope(seal(tx.previous, b"synthetic", aad, 2))
    with pytest.raises(RewrapRefused, match="credential_rewrap_unavailable"):
        await tx.call()
    assert tx.updates == 0


@pytest.mark.parametrize("kind", ["wrong_aad", "wrong_old_key", "unknown_epoch"])
async def test_wrong_envelope_never_cas(kind: str) -> None:
    tx = IdentityTx()
    aad = _aad(load_material(tx.state).binding)
    tx.replace_envelope(
        seal(tx.previous, b"synthetic", b"wrong", 1)
        if kind == "wrong_aad"
        else seal(tx.current, b"synthetic", aad, 1 if kind == "wrong_old_key" else 9)
    )
    before = dict(tx.state)
    with pytest.raises(RewrapRefused, match="credential_rewrap_unavailable"):
        await tx.call()
    _unchanged(before, tx.state)
    assert tx.updates == 0 and tx.rollbacks == 1


async def test_invalid_binding_refuses_before_transaction() -> None:
    tx = IdentityTx()
    for item, lease in (
        (replace(tx.item, tenant=UUID(int=0)), tx.lease),
        (replace(tx.item, digest=b"short"), tx.lease),
        (tx.item, replace(tx.lease, attempts=0)),
        (tx.item, replace(tx.lease, locked_by="\n")),
    ):
        with pytest.raises(RewrapRefused):
            await tx.call(item, lease)
    assert tx.entries == 0 and tx.events == []


@pytest.mark.parametrize(
    "kind",
    [
        "tenant",
        "mapping",
        "nonmark",
        "bad_mapping",
        "changed_owner",
        "record",
        "null_identity",
        "foreign_source",
        "bad_shape",
        "missing_state",
        "origin",
        "legacy",
        "standby",
        "lease",
    ],
)
async def test_unproved_authority_or_binding_refuses(kind: str) -> None:
    tx = IdentityTx()
    if kind == "tenant":
        tx.tenant_active = False
    elif kind == "mapping":
        tx.mapping_exists = False
    elif kind == "nonmark":
        tx.mapping["delete_policy"] = {"mode": "none"}
    elif kind == "bad_mapping":
        tx.mapping["identity"] = {}
    elif kind == "changed_owner":
        tx.mapping["owner_id"] = uuid4()
    elif kind == "record":
        tx.state["record_id"] = None
    elif kind == "null_identity":
        tx.state["identity_material_version"] = None
    elif kind == "foreign_source":
        tx.state["identity_material_source_dataset_id"] = uuid4()
    elif kind == "bad_shape":
        tx.state["identity_material_dek_nonce"] = b"short"
    elif kind == "missing_state":
        tx.state_exists = False
    elif kind == "origin":
        tx.origin_exists = False
    elif kind == "legacy":
        tx.rows = [_row("legacy_unverified", None, None, 1, tx.canaries[0])]
    elif kind == "standby":
        tx.rows = [_row("prepared", 1, 2, 3, v) for v in tx.canaries]
    else:
        tx.lease_fail_at = 1
    before = dict(tx.state)
    with pytest.raises(RewrapRefused, match="credential_rewrap_unavailable"):
        await tx.call()
    assert tx.updates == 0 and tx.rollbacks == 1
    _unchanged(before, tx.state)


@pytest.mark.parametrize(
    "kind",
    [
        "stale",
        "store",
        "missing_field",
        "business_changed",
        "wrap_changed",
        "late_epoch",
        "early_lease",
        "late_lease",
    ],
)
async def test_incomplete_or_unproved_cas_rolls_back(kind: str) -> None:
    tx = IdentityTx()
    if kind == "late_epoch":
        tx.epoch_flip_after_cas = True
    elif kind == "early_lease":
        tx.lease_fail_at = 3
    elif kind == "late_lease":
        tx.lease_fail_at = 4
    else:
        tx.cas_mode = kind
    before = dict(tx.state)
    with pytest.raises(RewrapRefused, match="^credential_rewrap_unavailable$"):
        await tx.call()
    _unchanged(before, tx.state)
    assert tx.rollbacks == 1
    expected = 0 if kind in ("stale", "store", "early_lease") else 1
    assert tx.updates == expected
