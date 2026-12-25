"""Unit-level SQL binding, encryption and transaction-contract tests.

These use an intentionally isolated recording Tx driver, not a database
simulation claimed as RLS. Actual cross-tenant RLS is tested separately live.
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from datafoundation.config import Secret
from datafoundation.connect.repository import (
    SourceConflict,
    create_database_source,
    credential_status,
    load_password,
    replace_password,
)
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.store.db import Tx
from datafoundation.store.sealing import DecryptError
from tests.support.source_epoch import legacy_epoch_rows

TENANT = UUID(int=1)
OWNER = UUID(int=2)
SOURCE = UUID(int=3)
MASTER = Secret(base64.b64encode(bytes(range(32))).decode())
SPEC = DatabaseSource(
    "sales",
    "Sales",
    "postgresql",
    PostgresConfig(host="db.example.com", database="sales", username="reader", sslmode="require"),
)


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.result: dict[str, Any] | None = None

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((" ".join(sql.split()), args))
        return "OK"

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append((" ".join(sql.split()), args))
        assert "FROM df.key_epoch_state" in sql
        return legacy_epoch_rows(MASTER)

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        self.calls.append((" ".join(sql.split()), args))
        return self.result


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-43")
async def test_create_sql_contains_no_clear_password_and_sealed_identity() -> None:
    driver = Recorder()
    source = await create_database_source(
        Tx(driver), TENANT, OWNER, SPEC, MASTER, Secret("private-synthetic")
    )
    assert len(driver.calls) == 3
    assert "FROM df.key_epoch_state" in driver.calls[0][0]
    insert, args = driver.calls[1]
    assert "INSERT INTO df.sources" in insert
    assert args[:3] == (source, TENANT, SPEC.key)
    assert "private-synthetic" not in repr(args)
    assert args[-1] == 1 and args[-2] == OWNER
    sql, args = driver.calls[2]
    assert "ON CONFLICT (tenant_id, owner_kind, owner_id)" in sql
    assert args[:3] == (TENANT, source, 1)
    assert b"private-synthetic" not in args[-1]
    driver.result = dict(
        zip(("kek_id", "wrapped_dek", "dek_nonce", "nonce", "ciphertext"), args[3:], strict=True)
    )
    result = await load_password(Tx(driver), TENANT, source, 1, MASTER)
    assert result.reveal() == "private-synthetic"
    assert driver.calls[-2][1] == (TENANT, source, 1)
    assert "c.tenant_id=s.tenant_id" in driver.calls[-2][0]
    assert "FROM df.key_epoch_state" in driver.calls[-1][0]
    with pytest.raises(DecryptError):
        await load_password(Tx(driver), UUID(int=9), source, 1, MASTER)
    driver.calls.clear()
    await create_database_source(Tx(driver), TENANT, OWNER, SPEC, MASTER, None)
    assert len(driver.calls) == 1 and driver.calls[0][1][-1] == 0


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-43")
async def test_replace_sql_uses_locked_cas_erases_ciphertext_and_invalidates_config() -> None:
    driver = Recorder()
    for row in (
        None,
        {"config_version": 2, "credential_version": 1, "lifecycle": "draft"},
        {"config_version": 1, "credential_version": 1, "lifecycle": "enabled"},
    ):
        driver.result = row
        driver.calls.clear()
        with pytest.raises(SourceConflict):
            await replace_password(Tx(driver), TENANT, SOURCE, 1, MASTER, None)
        assert len(driver.calls) == 1
        assert driver.calls[0][1] == (TENANT, SOURCE)
        assert "FOR UPDATE" in driver.calls[0][0]
    driver.result = {"config_version": 1, "credential_version": 1, "lifecycle": "disabled"}
    driver.calls.clear()
    assert await replace_password(Tx(driver), TENANT, SOURCE, 1, MASTER, Secret("replacement")) == 2
    assert "FROM df.key_epoch_state" in driver.calls[1][0]
    assert driver.calls[2][1][:3] == (TENANT, SOURCE, 2)
    assert "config_version=config_version+1" in driver.calls[3][0]
    assert driver.calls[3][1] == (TENANT, SOURCE, 2)
    driver.result = {"config_version": 2, "credential_version": 2, "lifecycle": "disabled"}
    driver.calls.clear()
    assert await replace_password(Tx(driver), TENANT, SOURCE, 2, MASTER, None) == 3
    assert "DELETE FROM df.sealed_secrets" in driver.calls[1][0]
    assert driver.calls[1][1] == (TENANT, SOURCE)
    assert driver.calls[2][1] == (TENANT, SOURCE, 3)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-43")
async def test_credential_public_summary_and_missing_rows_never_decrypt() -> None:
    driver = Recorder()
    driver.result = {"updated_at": datetime(2026, 12, 24, tzinfo=UTC), "credential_version": 2}
    status = await credential_status(Tx(driver), TENANT, SOURCE)
    assert status.set and status.version == 2 and status.updated_at == driver.result["updated_at"]
    assert driver.calls[-1][1] == (TENANT, SOURCE)
    assert "c.version=s.credential_version" in driver.calls[-1][0]
    driver.result = {"updated_at": None, "credential_version": 3}
    assert not (await credential_status(Tx(driver), TENANT, SOURCE)).set
    driver.result = None
    with pytest.raises(SourceConflict, match="source_not_found"):
        await credential_status(Tx(driver), TENANT, SOURCE)
    with pytest.raises(SourceConflict, match="credential_missing"):
        await load_password(Tx(driver), TENANT, SOURCE, 1, MASTER)


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-05")
async def test_probe_record_cas_and_enable_locked_contract() -> None:
    from datafoundation.connect.postgres import ProbeResult
    from datafoundation.connect.repository import record_probe, require_verified_for_enable

    class ProbeRecorder(Recorder):
        applied = True

        async def fetchval(self, sql: str, *args: Any) -> bool:
            self.calls.append((" ".join(sql.split()), args))
            return self.applied

    driver = ProbeRecorder()
    tx = Tx(driver)
    result = ProbeResult(True, "ok", (), "16.2", 1, datetime(2026, 12, 24, tzinfo=UTC))
    assert await record_probe(tx, TENANT, SOURCE, 2, result)
    sql, args = driver.calls[-1]
    assert "config_version=$3" in sql and "connectivity_checked_at < $6" in sql
    assert args[:5] == (TENANT, SOURCE, 2, "ok", "ok")
    driver.applied = False
    assert not await record_probe(tx, TENANT, SOURCE, 2, result)
    with pytest.raises(ValueError):
        await record_probe(
            tx, TENANT, SOURCE, 2, ProbeResult(True, "auth_failed", (), "", 1, result.checked_at)
        )
    for row, code in (
        (None, "source_state_invalid"),
        ({"lifecycle": "enabled"}, "source_state_invalid"),
        (
            {
                "lifecycle": "draft",
                "config_version": 2,
                "connectivity_config_version": 1,
                "connectivity_status": "ok",
            },
            "source_not_verified",
        ),
    ):
        driver.result = row
        with pytest.raises(SourceConflict, match=code):
            await require_verified_for_enable(tx, TENANT, SOURCE)
        assert "FOR UPDATE" in driver.calls[-1][0]
    driver.result = {
        "lifecycle": "disabled",
        "config_version": 2,
        "credential_version": 1,
        "connectivity_config_version": 2,
        "connectivity_status": "ok",
    }
    assert await require_verified_for_enable(tx, TENANT, SOURCE) == 2
    driver.result["lifecycle"] = "enabled"
    with pytest.raises(SourceConflict, match="source_version_conflict"):
        await replace_password(tx, TENANT, SOURCE, 2, MASTER, Secret("synthetic"), verified=result)
    driver.applied = True
    assert (
        await replace_password(tx, TENANT, SOURCE, 2, MASTER, Secret("synthetic"), verified=result)
        == 3
    )
