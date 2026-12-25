"""Real PG tenant-RLS metadata fixture; NOT actual native lake provisioning.

Fixture owner creates only synthetic metadata records in an ordinary migrated
test database. The product reader neither creates roles/schemas nor opens
DuckDB or decrypts any credential.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from datafoundation.store import Database
from datafoundation.store.lake_catalog import (
    LakeCatalogIdentity,
    LakeCatalogUnavailable,
    read_local_lake_catalog,
)
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db


@pytest.mark.live
@pytest.mark.security
def test_real_rls_catalog_exact_identity_and_no_side_effects(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        ids = {
            key: uuid4()
            for key in (
                "a",
                "b",
                "missing",
                "pending",
                "disabled",
                "suspended",
                "flag_off",
                "path_mismatch",
                "s3",
                "bad_format",
                "calendar_interval",
                "no_init_time",
            )
        }
        now = datetime.now(UTC)
        for key, tenant in ids.items():
            suspended = key == "suspended"
            await migrated_db.owner_fetch(
                "INSERT INTO df.tenants(id,name,status,suspended_reason,lake_enabled) "
                "VALUES($1,'Synthetic catalog',$2,$3,$4)",
                tenant,
                "suspended" if suspended else "active",
                "operator" if suspended else "",
                key != "flag_off",
            )
            if key == "missing":
                continue
            ident = LakeCatalogIdentity(tenant)
            path = ident.local_data_path
            if key == "path_mismatch":
                # The historical regex/substring constraint permits this
                # row; it is not a valid local path for this tenant. No
                # external service or filesystem path is actually touched.
                path = f"s3://fixture.invalid/{tenant}/{ids['b']}/"
            if key == "s3":
                path = f"s3://fixture.invalid/{tenant}/"
            status = {"pending": "provisioning", "disabled": "disabled"}.get(key, "active")
            await migrated_db.owner_fetch(
                """INSERT INTO df.tenant_lake_catalogs(
                      tenant_id,metadata_schema,db_role,data_path,storage,encrypted,
                      status,ducklake_format,expire_older_than,provisioned_at)
                   VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9::text::interval,$10)""",
                tenant,
                ident.metadata_schema,
                ident.db_role,
                path,
                "s3" if key == "s3" else "local",
                key == "s3",
                status,
                "1.0" if key == "bad_format" else "1.1",
                "1 month" if key == "calendar_interval" else "7 days",
                None if key == "no_init_time" else now,
            )

        names = [LakeCatalogIdentity(t).metadata_schema for t in ids.values()]
        roles = [LakeCatalogIdentity(t).db_role for t in ids.values()]

        async def inspect() -> tuple[list[object], list[object], int, int]:
            rows = await migrated_db.owner_fetch(
                "SELECT * FROM df.tenant_lake_catalogs ORDER BY tenant_id"
            )
            secrets = await migrated_db.owner_fetch("SELECT * FROM df.sealed_secrets ORDER BY id")
            role_count = await migrated_db.owner_fetch(
                "SELECT count(*) AS n FROM pg_catalog.pg_roles WHERE rolname=ANY($1::text[])",
                roles,
            )
            schema_count = await migrated_db.owner_fetch(
                "SELECT count(*) AS n FROM pg_catalog.pg_namespace WHERE nspname=ANY($1::text[])",
                names,
            )
            return list(rows), list(secrets), role_count[0]["n"], schema_count[0]["n"]

        before = await inspect()
        assert before[2:] == (0, 0)
        assert before[1] == []

        # Verify actual SQL RLS separately. Calling this trusted primitive
        # with another authorized tenant is a separate legitimate context,
        # never a browser/user-level authorization mechanism.
        for own, other in (("a", "b"), ("b", "a")):
            async with db.in_tenant(ids[own]) as tx:
                visible = await tx.fetch("SELECT tenant_id FROM df.tenant_lake_catalogs")
                assert [row["tenant_id"] for row in visible] == [ids[own]]
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.tenant_lake_catalogs WHERE tenant_id=$1",
                        ids[other],
                    )
                    == 0
                )
            result = await read_local_lake_catalog(db, ids[own])
            assert result.identity == LakeCatalogIdentity(ids[own])
            assert (
                result.identity.metadata_schema != LakeCatalogIdentity(ids[other]).metadata_schema
            )

        for key, code in (
            ("missing", "missing"),
            ("pending", "inactive"),
            ("disabled", "inactive"),
            ("suspended", "inactive"),
            ("flag_off", "inactive"),
            ("path_mismatch", "invalid"),
            ("s3", "storage_unsupported"),
            ("bad_format", "invalid"),
            ("calendar_interval", "invalid"),
            ("no_init_time", "invalid"),
        ):
            with pytest.raises(LakeCatalogUnavailable, match="^lake_catalog_" + code + "$") as err:
                await read_local_lake_catalog(db, ids[key])
            assert err.value.code == code
        with pytest.raises(LakeCatalogUnavailable, match="^lake_catalog_missing$"):
            await read_local_lake_catalog(db, uuid4())

        # No INSERT/UPDATE of metadata, credential change, role or physical
        # schema creation. These are synthetic rows, not proof of lake setup.
        assert await inspect() == before

    run(with_db(migrated_db, body))
