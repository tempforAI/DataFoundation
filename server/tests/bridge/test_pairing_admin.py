"""Offline-admin boundaries without external calls or production data."""

from __future__ import annotations

import secrets
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest

from datafoundation.bridge import pairing_admin
from datafoundation.bridge.client import ZensClient
from datafoundation.bridge.paired_sso import PairedSso, _unseal
from datafoundation.config import Role, load_settings
from datafoundation.store import Database
from tests.bridge.test_bridge_edges import legacy_test_ring, paired_rows
from tests.bridge.test_jwks_manifest_store import ReplicaDb
from tests.bridge.test_pairing_runtime import paired_fixture
from tests.bridge.test_sso_flow import Setup
from tests.support.env import base_env

pytestmark = pytest.mark.security


class AdminDb(ReplicaDb):
    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append(("execute", sql, *args))
        return "UPDATE 1"


@pytest.mark.parametrize("mode", ["success", "changed", "malformed", "ambiguous"])
@pytest.mark.asyncio
async def test_rotate_sealed_only_and_no_duplicate_remote_exchange(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    settings, row, key = paired_rows()
    old_secret = _unseal(await legacy_test_ring(settings), key)
    row["client_id"] = uuid4()
    new_secret = "zcs_" + secrets.token_urlsafe(32)
    expiry = datetime.now(UTC) + timedelta(minutes=59)
    sent = 0

    def response(request: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent += 1
        if mode == "ambiguous":
            raise httpx.ReadTimeout("lost", request=request)
        return httpx.Response(
            200,
            json={
                "client_secret": "bad" if mode == "malformed" else new_secret,
                "previous_valid_until": expiry.isoformat(),
            },
        )

    setup = Setup()
    client = ZensClient(settings.zens_url, transport=httpx.MockTransport(response))
    paired = replace(paired_fixture(setup, client), credentials=(str(row["client_id"]), old_secret))

    async def load(*args: Any, **kwargs: Any) -> PairedSso:
        return paired

    monkeypatch.setattr(pairing_admin, "load_paired_sso", load)
    if mode == "changed":
        row["client_id"] = uuid4()
    fake = AdminDb(rows=[row, key], epoch_settings=settings)
    try:
        if mode == "success":
            assert (
                await pairing_admin.rotate_pairing_secret(cast(Database, fake), settings) == expiry
            )
            assert sent == 1
            assert any(
                x[0] == "execute" and "UPDATE df.platform_secrets" in x[1] for x in fake.calls
            )
            assert all(new_secret not in str(x) and old_secret not in str(x) for x in fake.calls)
        else:
            with pytest.raises(pairing_admin.PairAdminError):
                await pairing_admin.rotate_pairing_secret(cast(Database, fake), settings)
            assert sent == (0 if mode == "changed" else 1)
            assert not any(
                x[0] == "execute" and "UPDATE df.platform_secrets" in x[1] for x in fake.calls
            )
    finally:
        await setup.client.aclose()


@pytest.mark.asyncio
async def test_admin_reset_preserves_business_and_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = load_settings(base_env(), Role.SERVER)
    tenant = uuid4()
    suspended = []

    async def suspend(db: Database, tid: Any, reason: str, clock: Any) -> int:
        suspended.append((tid, reason))
        return 1

    monkeypatch.setattr(pairing_admin, "suspend_tenant", suspend)
    fake = AdminDb(
        rows=[{"state": "paired"}],
        values=[1],
        fetched=[{"id": tenant, "status": "active"}],
        epoch_settings=settings,
    )
    result = await pairing_admin.reset_pairing(cast(Database, fake), settings)
    assert result.changed and result.tenants_suspended == 1
    assert suspended == [(tenant, "installation_revoked")]
    deletes = [x[1] for x in fake.calls if x[0] == "execute" and x[1].startswith("DELETE")]
    assert set(deletes) == {"DELETE FROM df.zens_jwks_keys", "DELETE FROM df.sso_login_states"}
    second = AdminDb(rows=[{"state": "unpaired"}], fetched=[{"id": tenant, "status": "suspended"}])
    result = await pairing_admin.reset_pairing(cast(Database, second), settings)
    assert not result.changed and result.tenants_suspended == 0
    assert not any(x[0] == "execute" and "UPDATE df.platform_secrets" in x[1] for x in second.calls)


@pytest.mark.asyncio
async def test_rotation_requires_existing_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    async def none(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(pairing_admin, "load_paired_sso", none)
    settings = load_settings(base_env(), Role.SERVER)
    with pytest.raises(pairing_admin.PairAdminError, match="not_paired"):
        await pairing_admin.rotate_pairing_secret(cast(Database, AdminDb()), settings)
