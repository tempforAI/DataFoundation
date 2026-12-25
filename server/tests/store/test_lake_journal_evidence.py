"""Shape and immutable identity tests; actual owner/native gate still pending."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from datafoundation.store.lake_journal_evidence import (
    ClaimedInitialization,
    CommittedNativeStart,
    JournalEvidenceError,
    JournalPhysical,
    LiveInitializationGuard,
    ObservedPristineInventory,
    envelope_fingerprint,
)
from datafoundation.store.sealing import Sealed


def test_evidence_must_bind_exact_attempt_and_guard() -> None:
    now = datetime.now(UTC)
    physical = JournalPhysical(-1234, 4, 5, 6)
    envelope = Sealed(1, b"a" * 48, b"b" * 12, b"c" * 12, b"d" * 20)
    digest = envelope_fingerprint(envelope)
    assert digest == hashlib.sha256(b"a" * 48 + b"b" * 12 + b"c" * 12 + b"d" * 20).digest()
    claim = ClaimedInitialization(
        uuid4(),
        uuid4(),
        uuid4(),
        "df-lake-c-" + uuid4().hex,
        physical,
        2,
        uuid4(),
        1,
        now,
        1,
        digest,
        now,
        now,
    )
    guard = LiveInitializationGuard(claim.tenant_id, physical, 123, now)
    start = CommittedNativeStart(claim, guard, 2)
    assert start.claim == claim
    with pytest.raises(JournalEvidenceError):
        CommittedNativeStart(claim, replace(guard, tenant_id=uuid4()), 2)
    with pytest.raises(JournalEvidenceError):
        CommittedNativeStart(claim, replace(guard, physical=replace(physical, schema_oid=7)), 2)
    with pytest.raises(JournalEvidenceError):
        CommittedNativeStart(claim, guard, 1)
    with pytest.raises(JournalEvidenceError):
        replace(claim, nonce="untrusted")
    with pytest.raises(JournalEvidenceError):
        replace(claim, credential_fingerprint=b"short")
    with pytest.raises(JournalEvidenceError):
        replace(guard, pid=0)
    assert "df-lake-c-" not in repr(start)


def test_inventory_carrier_rejects_unbounded_or_wrong_shape() -> None:
    observed = ObservedPristineInventory(0, b"x" * 32, 2, 3, 4, 5)
    assert observed.snapshot_id == 0
    with pytest.raises(JournalEvidenceError):
        replace(observed, lake_ino=0)
    with pytest.raises(JournalEvidenceError):
        replace(observed, inventory_sha256=b"")
    with pytest.raises(JournalEvidenceError):
        replace(observed, snapshot_id=-1)


@pytest.mark.asyncio
async def test_journal_epoch_hook_rejects_legacy_and_changed_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Control-plane injection only. The ring is cryptographically resolved
    # from synthetic material, but no real metadata/guard/native proof.
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from typing import cast

    from datafoundation.config import Secret
    from datafoundation.store import lake_journal_prepare
    from datafoundation.store.key_epoch import EpochKeyring
    from datafoundation.store.key_epoch_db import LegacyKeyring
    from datafoundation.store.lake_prepare import LakePreparationError, PreparedLakeCatalog
    from tests.support.env import random_key
    from tests.support.source_epoch import synthetic_ring

    tenant, sid, stamp = uuid4(), uuid4(), datetime.now(UTC)
    envelope = Sealed(1, b"a" * 48, b"b" * 12, b"c" * 12, b"d" * 20)
    claim = ClaimedInitialization(
        tenant,
        uuid4(),
        uuid4(),
        "df-lake-c-" + uuid4().hex,
        JournalPhysical(1234, 4, 5, 6),
        1,
        sid,
        1,
        stamp,
        1,
        envelope_fingerprint(envelope),
        stamp,
        stamp,
    )
    master = Secret(random_key())
    ring = synthetic_ring(master)
    calls: list[bool] = []

    @asynccontextmanager
    async def platform() -> AsyncIterator[object]:
        yield object()

    async def load(*_args: object, for_write: bool) -> EpochKeyring:
        calls.append(for_write)
        return ring

    snapshot = SimpleNamespace(
        identity=SimpleNamespace(tenant_id=tenant),
        secret_id=sid,
        secret_version=1,
        secret_updated=stamp,
        envelope=envelope,
        tenant_updated=stamp,
        catalog_updated=stamp,
    )
    obj = SimpleNamespace(
        _journal_claim=claim,
        _snapshot=snapshot,
        _db=SimpleNamespace(platform=platform),
        _settings=SimpleNamespace(master_key=master, master_key_previous=None),
    )
    prepared = cast(PreparedLakeCatalog, obj)
    monkeypatch.setattr(lake_journal_prepare, "load_db_keyring", load)
    assert await lake_journal_prepare.journal_ring(prepared) is ring
    assert calls == [True]
    snapshot.envelope = replace(envelope, ciphertext=b"other")
    with pytest.raises(LakePreparationError, match="changed"):
        await lake_journal_prepare.journal_ring(prepared)
    assert calls == [True]  # wrong encrypted envelope denied before keyring lookup
    snapshot.envelope = envelope

    async def legacy(*_args: object, for_write: bool) -> LegacyKeyring:
        assert for_write
        return LegacyKeyring(1, True, True, master)

    monkeypatch.setattr(lake_journal_prepare, "load_db_keyring", legacy)
    with pytest.raises(LakePreparationError, match="credential_invalid"):
        await lake_journal_prepare.journal_ring(prepared)


@pytest.mark.asyncio
async def test_journal_bound_handle_never_enters_legacy_random_nonce_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datafoundation.engine import lake_mount
    from datafoundation.engine.factory import EngineUnavailable, SnapshotSpec
    from datafoundation.store.lake_prepare import PreparedLakeCatalog

    # Marked type-exact instance, no actual DB/native handle. Legacy path
    # must reject before reserving/attempting either.
    prepared = object.__new__(PreparedLakeCatalog)
    prepared._journal_claim = object()  # type: ignore[assignment]
    monkeypatch.setattr(lake_mount, "_RESERVATION", object())
    spec = SnapshotSpec(tmp_path, tmp_path, uuid4(), role="worker", job_id=uuid4())
    with pytest.raises(EngineUnavailable, match="lake native mount unavailable"):
        await lake_mount.initialize_reserved_local_lake(spec, prepared)
