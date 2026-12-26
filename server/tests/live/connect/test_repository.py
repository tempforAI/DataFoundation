from __future__ import annotations

import base64
import uuid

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
from datafoundation.store import Database
from datafoundation.store.sealing import DecryptError
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_tenant

pytestmark = pytest.mark.live


@pytest.mark.security
@pytest.mark.req("06:C-43")
def test_credential_storage_and_tenant_rls(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        other = await new_tenant(db)
        master = Secret(base64.b64encode(bytes(range(32))).decode())
        await initialize_source_epoch(db, master)
        wrong = Secret(base64.b64encode(bytes(reversed(range(32)))).decode())
        spec = DatabaseSource(
            "customer",
            "Customer",
            "postgresql",
            PostgresConfig(
                host="db.example.com", database="customer", username="reader", sslmode="require"
            ),
        )
        async with db.in_tenant(tenant) as tx:
            source = await create_database_source(
                tx, tenant, uuid.uuid4(), spec, master, Secret("synthetic-original")
            )
            clear = await create_database_source(
                tx,
                tenant,
                uuid.uuid4(),
                DatabaseSource("second", "Second", spec.kind, spec.config),
                master,
                None,
            )
            assert not (await credential_status(tx, tenant, clear)).set
            status = await credential_status(tx, tenant, source)
            assert status.set and status.version == 1 and status.updated_at is not None
            config = await tx.fetchval("SELECT config::text FROM df.sources WHERE id=$1", source)
            assert "password" not in config and "synthetic" not in config
            ciphertext = await tx.fetchval(
                "SELECT ciphertext FROM df.sealed_secrets WHERE owner_id=$1", source
            )
            assert b"synthetic-original" not in ciphertext
            assert (
                await load_password(tx, tenant, source, 1, master)
            ).reveal() == "synthetic-original"
            with pytest.raises(DecryptError):
                await load_password(tx, tenant, source, 1, wrong)
        async with db.in_tenant(other) as tx:
            with pytest.raises(SourceConflict):
                await credential_status(tx, tenant, source)
            with pytest.raises(SourceConflict):
                await load_password(tx, tenant, source, 1, master)
            with pytest.raises(SourceConflict):
                await replace_password(tx, tenant, source, 1, master, None)
        async with db.in_tenant(tenant) as tx:
            assert (
                await replace_password(
                    tx, tenant, source, 1, master, Secret("synthetic-replacement")
                )
                == 2
            )
            with pytest.raises(SourceConflict):
                await load_password(tx, tenant, source, 1, master)
            assert (
                await load_password(tx, tenant, source, 2, master)
            ).reveal() == "synthetic-replacement"
            with pytest.raises(SourceConflict):
                await replace_password(tx, tenant, source, 1, master, None)
            assert await replace_password(tx, tenant, source, 2, master, None) == 3
            assert not (await credential_status(tx, tenant, source)).set
            assert (
                await tx.fetchval(
                    "SELECT count(*) FROM df.sealed_secrets WHERE owner_id=$1", source
                )
                == 0
            )
            await tx.execute("UPDATE df.sources SET lifecycle='enabled' WHERE id=$1", source)
            with pytest.raises(SourceConflict):
                await replace_password(tx, tenant, source, 3, master, Secret("not-written"))

    run(with_db(migrated_db, body))


@pytest.mark.security
@pytest.mark.req("06:C-05")
def test_probe_cas_and_enable_preconditions(migrated_db: MetaDb) -> None:
    from datetime import UTC, datetime, timedelta

    from datafoundation.connect.postgres import ProbeResult
    from datafoundation.connect.repository import record_probe, require_verified_for_enable

    async def body(db: Database) -> None:
        tenant = await new_tenant(db)
        other = await new_tenant(db)
        master = Secret(base64.b64encode(bytes(range(32))).decode())
        await initialize_source_epoch(db, master)
        spec = DatabaseSource(
            "customer",
            "Customer",
            "postgresql",
            PostgresConfig(
                host="db.example.com", database="customer", username="reader", sslmode="require"
            ),
        )
        now = datetime(2026, 12, 24, tzinfo=UTC)
        ok = ProbeResult(True, "ok", (), "16.2", 4, now)
        failed = ProbeResult(False, "auth_failed", (), "", 6, now + timedelta(seconds=2))
        async with db.in_tenant(tenant) as tx:
            source = await create_database_source(
                tx, tenant, uuid.uuid4(), spec, master, Secret("synthetic")
            )
            with pytest.raises(SourceConflict, match="source_not_verified"):
                await require_verified_for_enable(tx, tenant, source)
            assert await record_probe(tx, tenant, source, 1, ok)
            assert await require_verified_for_enable(tx, tenant, source) == 1
            assert await record_probe(tx, tenant, source, 1, failed)
            assert not await record_probe(tx, tenant, source, 1, ok)
            with pytest.raises(SourceConflict, match="source_not_verified"):
                await require_verified_for_enable(tx, tenant, source)
            assert await replace_password(tx, tenant, source, 1, master, Secret("new")) == 2
            row = await tx.fetchrow(
                "SELECT connectivity_status,connectivity_config_version "
                "FROM df.sources WHERE id=$1",
                source,
            )
            assert (
                row is not None
                and row["connectivity_status"] == "failed"
                and row["connectivity_config_version"] == 1
            )
            assert not await record_probe(tx, tenant, source, 1, failed)
            assert await record_probe(tx, tenant, source, 2, ok)
            assert await require_verified_for_enable(tx, tenant, source) == 2
            await tx.execute("UPDATE df.sources SET lifecycle='enabled' WHERE id=$1", source)
            assert await record_probe(tx, tenant, source, 2, failed)
            assert (
                await tx.fetchval("SELECT lifecycle FROM df.sources WHERE id=$1", source)
                == "enabled"
            )
            with pytest.raises(SourceConflict, match="source_state_invalid"):
                await require_verified_for_enable(tx, tenant, source)
            with pytest.raises(ValueError):
                await record_probe(
                    tx, tenant, source, 2, ProbeResult(True, "auth_failed", (), "", 1, now)
                )
        async with db.in_tenant(other) as tx:
            assert not await record_probe(tx, tenant, source, 2, failed)
            with pytest.raises(SourceConflict, match="source_state_invalid"):
                await require_verified_for_enable(tx, tenant, source)

    run(with_db(migrated_db, body))
