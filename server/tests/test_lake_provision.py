"""Default-off policy and fixed, non-secret results without a DB."""

from __future__ import annotations

import re
from typing import cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import asyncpg
import pytest

from datafoundation.config import Secret
from datafoundation.store import Database
from datafoundation.store import lake_provision as p
from tests.support.env import random_key


@pytest.mark.asyncio
async def test_reserved_provisioning_never_connects_without_explicit_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect = AsyncMock(side_effect=AssertionError("unexpected admin connection"))
    monkeypatch.setattr(asyncpg, "connect", connect)
    for enabled, tenant, code in (
        (False, uuid4(), "disabled"),
        (True, cast(UUID, "unsafe tenant"), "invalid_request"),
    ):
        with pytest.raises(p.LakeProvisionError, match=code):
            await p.provision_local_catalog(
                Secret("synthetic"),
                runtime_db=cast(Database, object()),
                master_key=Secret(random_key()),
                tenant_id=tenant,
                explicit_operator_request=enabled,
            )
    connect.assert_not_awaited()


def test_scram_verifier_has_fixed_sql_literal_safe_alphabet_and_fresh_salt() -> None:
    # Independent runtime login test uses actual PostgreSQL SCRAM auth.
    password = b"synthetic-only-password"
    first = p._scram_verifier(password)
    second = p._scram_verifier(password)
    if first == second or password.decode() in first or password.decode() in second:
        raise AssertionError("unexpected synthetic credential material")
    assert re.fullmatch(
        r"SCRAM-SHA-256\$4096:[A-Za-z0-9+/=]+\$[A-Za-z0-9+/=]+:[A-Za-z0-9+/=]+", first
    )
