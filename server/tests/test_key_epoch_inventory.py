"""Synthetic R0 inventory controls; actual AES-GCM wrappers, no mutation or IO."""

from __future__ import annotations

import base64
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from datafoundation.config import Secret
from datafoundation.connect.credentials import credential_aad
from datafoundation.connect.master_sync.material import IdentityBinding, _aad
from datafoundation.store import Database
from datafoundation.store import key_epoch_inventory as inventory
from datafoundation.store.sealing import (
    CANARY_NAME,
    CANARY_PLAINTEXT,
    Sealed,
    platform_aad,
    seal,
    unseal,
)


def _new_secret() -> Secret:
    return Secret(base64.b64encode(secrets.token_bytes(32)).decode())


def platform_row(name: str, key: Secret, plain: bytes, *, epoch: int = 1) -> dict[str, Any]:
    s = seal(key, plain, platform_aad(name, 1), epoch)
    return {
        "name": name,
        "version": 1,
        "kek_id": s.kek_id,
        "wrapped_dek": s.wrapped_dek,
        "dek_nonce": s.dek_nonce,
        "canary_nonce": s.nonce if name == CANARY_NAME else None,
        "canary_ciphertext": s.ciphertext if name == CANARY_NAME else None,
    }


def tenant_row(
    tenant: UUID, kind: str, key: Secret, plain: bytes, *, epoch: int = 1
) -> dict[str, Any]:
    owner = tenant if kind == "lake_catalog_password" else uuid4()
    s = seal(key, plain, credential_aad(tenant, owner, 1), epoch)
    return {
        "tenant_id": tenant,
        "owner_kind": kind,
        "owner_id": owner,
        "version": 1,
        "kek_id": s.kek_id,
        "wrapped_dek": s.wrapped_dek,
        "dek_nonce": s.dek_nonce,
    }


def identity_row(tenant: UUID, key: Secret, plain: bytes, *, epoch: int = 1) -> dict[str, Any]:
    b = IdentityBinding(tenant, uuid4(), uuid4(), bytes(32), bytes([1]) * 32, uuid4(), uuid4())
    s = seal(key, plain, _aad(b), epoch)
    return {
        "tenant_id": tenant,
        "master_sync_id": b.mapping_id,
        "source_dataset_id": b.source_dataset_id,
        "config_digest": b.config_digest,
        "identity_digest": b.identity_digest,
        "run_id": b.run_id,
        "job_id": b.job_id,
        "version": 1,
        "kek_id": s.kek_id,
        "wrapped_dek": s.wrapped_dek,
        "dek_nonce": s.dek_nonce,
    }


@dataclass
class ReadTx:
    parent: Fake
    tenant: UUID | None = None

    async def fetch(self, sql: str, *args: object) -> list[dict[str, Any]]:
        normalized = " ".join(sql.split()).lower()
        assert normalized.startswith("select ") and " limit " in normalized
        if "from df.platform_secrets" in normalized:
            assert self.tenant is None
            assert "case when name='master_key_canary' then ciphertext end" in normalized
            assert len(args) == 1 and type(args[0]) is int
            return self.parent.platform_rows[: args[0]]
        if "from df.list_tenants()" in normalized:
            assert self.tenant is None
            assert "where status='active'" not in normalized
            assert len(args) == 1 and type(args[0]) is int
            return [{"id": t} for t in self.parent.tenants[: args[0]]]
        assert self.tenant is not None and args[0] == self.tenant and type(args[1]) is int
        assert "ciphertext" not in normalized
        if "from df.sealed_secrets" in normalized:
            return self.parent.sealed_rows.get(self.tenant, [])[: args[1]]
        assert "from df.master_sync_state" in normalized
        return self.parent.identity_rows.get(self.tenant, [])[: args[1]]


class Fake:
    def __init__(self, key: Secret, *, epoch: int = 1) -> None:
        a, b = uuid4(), uuid4()
        self.tenants = [a, b]
        self.platform_rows = [
            platform_row(CANARY_NAME, key, CANARY_PLAINTEXT, epoch=epoch),
            platform_row("zens_client_secret", key, b"synthetic pairing", epoch=epoch),
        ]
        self.sealed_rows = {
            a: [
                tenant_row(a, "source_credential", key, b"synthetic source", epoch=epoch),
                tenant_row(a, "action_params", key, b"synthetic params", epoch=epoch),
            ],
            b: [tenant_row(b, "lake_catalog_password", key, b"synthetic lake", epoch=epoch)],
        }
        self.identity_rows = {b: [identity_row(b, key, b"synthetic identity", epoch=epoch)]}

    @asynccontextmanager
    async def platform(self) -> AsyncIterator[ReadTx]:
        yield ReadTx(self)

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[ReadTx]:
        yield ReadTx(self, tenant)


@pytest.mark.asyncio
async def test_inventory_authenticates_all_three_stores_without_opening_business_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = _new_secret()
    fake = Fake(old)
    real_unseal = unseal
    calls: list[bytes] = []

    def only_canary(master: Secret, sealed: Sealed, aad: bytes) -> bytes:
        assert aad == platform_aad(CANARY_NAME, 1)
        calls.append(aad)
        return real_unseal(master, sealed, aad)

    monkeypatch.setattr(inventory, "unseal", only_canary)
    report = await inventory.observe_legacy_key_inventory(cast(Database, fake), old)
    assert report["observed_single_legacy_key"] is True
    assert report["by_wrap_match"] == {"current": 6}
    assert report["by_epoch"] == {1: 6}
    assert report["canary_key_match"] == "current"
    assert report["rotation_verified"] is report["global_snapshot"] is False
    assert report["scan_complete_within_limits"] is True
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_previous_only_same_epoch_mixed_and_wrong_key_are_distinguished() -> None:
    old, new, unrelated = _new_secret(), _new_secret(), _new_secret()
    fake = Fake(old)
    report = await inventory.observe_legacy_key_inventory(cast(Database, fake), new, old)
    assert report["canary_key_match"] == "previous"
    assert report["by_wrap_match"] == {"previous": 6}
    assert report["observed_single_legacy_key"] is True
    # This is not permission to activate or drop either key.
    assert report["rotation_verified"] is False

    a = fake.tenants[0]
    fake.sealed_rows[a].append(tenant_row(a, "source_credential", new, b"mixed legacy"))
    mixed = await inventory.observe_legacy_key_inventory(cast(Database, fake), new, old)
    assert mixed["by_epoch"] == {1: 7}
    assert mixed["by_wrap_match"] == {"current": 1, "previous": 6}
    assert mixed["observed_single_legacy_key"] is False
    wrong = await inventory.observe_legacy_key_inventory(cast(Database, fake), unrelated)
    assert wrong["canary_key_match"] == "neither"
    assert wrong["by_wrap_match"] == {"neither": 7}
    assert wrong["observed_single_legacy_key"] is False


@pytest.mark.asyncio
async def test_bad_canary_binding_tampered_wrap_and_unexpected_epoch_refuse_observation() -> None:
    key = _new_secret()
    fake = Fake(key)
    canary = fake.platform_rows[0]
    data = canary["canary_ciphertext"]
    canary["canary_ciphertext"] = data[:-1] + bytes([data[-1] ^ 1])
    result = await inventory.observe_legacy_key_inventory(cast(Database, fake), key)
    assert result["canary_key_match"] == "neither"
    assert result["by_wrap_match"] == {"current": 6}
    assert result["observed_single_legacy_key"] is False

    fake = Fake(key)
    fake.platform_rows.pop(0)
    missing = await inventory.observe_legacy_key_inventory(cast(Database, fake), key)
    assert missing["canary_key_match"] == "missing"
    assert missing["observed_single_legacy_key"] is False

    fake = Fake(key)
    a, b = fake.tenants
    # A validly authenticated envelope copied between tenants or kinds is not a valid row.
    fake.sealed_rows[a].append(tenant_row(b, "source_credential", key, b"cross tenant"))
    fake.sealed_rows[a].append(
        tenant_row(a, "lake_catalog_password", key, b"lake") | {"owner_id": uuid4()}
    )
    fake.identity_rows[b][0]["run_id"] = uuid4()
    corrupt = await inventory.observe_legacy_key_inventory(cast(Database, fake), key)
    assert corrupt["by_wrap_match"] == {"current": 5, "invalid": 2, "neither": 1}
    assert corrupt["observed_single_legacy_key"] is False

    later = await inventory.observe_legacy_key_inventory(cast(Database, Fake(key, epoch=2)), key)
    assert later["legacy_canary_epoch"] == 2
    assert later["by_wrap_match"] == {"current": 6}
    assert later["observed_single_legacy_key"] is False


@pytest.mark.asyncio
async def test_limits_and_ambiguous_keys_never_claim_complete_rotation() -> None:
    key = _new_secret()
    fake = Fake(key)
    truncated = await inventory.observe_legacy_key_inventory(cast(Database, fake), key, row_limit=2)
    assert truncated["scan_complete_within_limits"] is False
    assert truncated["observed_single_legacy_key"] is False
    tenant_limit = await inventory.observe_legacy_key_inventory(
        cast(Database, fake), key, tenant_limit=1
    )
    assert tenant_limit["scan_complete_within_limits"] is False
    both = await inventory.observe_legacy_key_inventory(cast(Database, fake), key, key)
    assert both["canary_key_match"] == "both"
    assert both["by_wrap_match"] == {"both": 6}
    assert both["observed_single_legacy_key"] is False


@pytest.mark.parametrize(("rows", "tenants"), [(1, 1), (16385, 1), (True, 1), (2, 0), (2, 1025)])
@pytest.mark.asyncio
async def test_invalid_scan_limits_reject_before_observing(rows: int, tenants: int) -> None:
    with pytest.raises(inventory.InventoryInvalid, match="^key_inventory_invalid$"):
        await inventory.observe_legacy_key_inventory(
            cast(Database, object()), _new_secret(), row_limit=rows, tenant_limit=tenants
        )
