"""Real PG source metadata CAS across two same-generation edits."""

from __future__ import annotations

import base64
from dataclasses import replace

import pytest

from datafoundation.config import Secret
from datafoundation.connect import postgres, service
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.live.connect.test_postgres_probe import target  # noqa: F401
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant

pytestmark = pytest.mark.live


@pytest.mark.security
@pytest.mark.req("06:C-04")
def test_source_update_stale_metadata_stamp_does_not_overwrite(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],  # noqa: F811
    migrated_db: MetaDb,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, password, policy, _, _ = target
    monkeypatch.setattr(service, "pin_target", vars(postgres)["pin_target"])
    master = Secret(base64.b64encode(bytes(range(32))).decode())

    async def body(db: Database) -> None:
        await initialize_source_epoch(db, master)
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
            )
            await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        p = await resolve_session(db, owner.token)
        svc = service.SourceService(db, master, policy)
        spec = DatabaseSource("orders", "Orders", "postgresql", config)
        source = await svc.create(p, spec, password)
        async with db.in_tenant(tenant) as tx:
            first = await tx.fetchval("SELECT updated_at FROM df.sources WHERE id=$1", source.id)
        changed = await svc.update(
            p,
            source.id,
            1,
            replace(spec, name="New name"),
            expected_updated_at=first,
        )
        assert changed.name == "New name" and changed.config_version == 1
        with pytest.raises(SourceConflict, match="source_version_conflict"):
            await svc.update(
                p,
                source.id,
                1,
                replace(spec, description="Stale edit"),
                expected_updated_at=first,
            )
        async with db.in_tenant(tenant) as tx:
            row = await tx.fetchrow(
                "SELECT name,description,config_version,updated_at FROM df.sources WHERE id=$1",
                source.id,
            )
            assert row is not None and row["name"] == "New name"
            assert row["description"] == "" and row["config_version"] == 1
            assert row["updated_at"] > first
            assert (
                await tx.fetchval("SELECT count(*) FROM df.audit_log WHERE action='source.update'")
                == 1
            )
        result = await svc.update(
            p,
            source.id,
            1,
            replace(spec, name="New name", description="Fresh edit"),
            expected_updated_at=row["updated_at"],
        )
        assert result.name == "New name" and result.config_version == 1

    run(with_db(migrated_db, body))
