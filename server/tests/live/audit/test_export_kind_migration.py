"""Actual 0013 -> 0014 upgrade preserves query jobs and adds audit-only claim kind."""

from uuid import UUID

import pytest

from datafoundation.jobs.queue import claim, enqueue
from datafoundation.store import Database, migrate
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import APP_VERSION, with_db
from tests.support.tenants import new_tenant

pytestmark = pytest.mark.live


def test_upgrade_preserves_existing_jobs_and_separate_claim(ns_empty_db: MetaDb) -> None:
    files = migrate.load_migrations()
    through_audit = [f for f in files if f.version <= "0014_audit_export_kind"]
    assert through_audit[-2].version == "0013_ai_usage_reservations"
    assert through_audit[-1].version == "0014_audit_export_kind"
    run(migrate.migrate(ns_empty_db.owner_secret, APP_VERSION, through_audit[:-1]))

    async def create(db: Database) -> tuple[UUID, UUID | None]:
        tenant = await new_tenant(db)
        async with db.in_tenant(tenant) as tx:
            query = await enqueue(
                tx, tenant_id=tenant, kind="export_run", idempotency_key="query-old"
            )
        return tenant, query

    tenant, query = run(with_db(ns_empty_db, create))
    report = run(migrate.migrate(ns_empty_db.owner_secret, APP_VERSION, through_audit))
    assert report.applied == ("0014_audit_export_kind",)

    async def verify(db: Database) -> UUID:
        async with db.in_tenant(tenant) as tx:
            audit = await enqueue(
                tx, tenant_id=tenant, kind="audit_export_run", idempotency_key="audit-new"
            )
        assert audit is not None and query is not None
        old = await claim(db, ("export_run",), 2, "old-worker")
        assert old is not None and old.id == query
        assert await claim(db, ("export_run",), 2, "old-worker") is None
        new = await claim(db, ("audit_export_run",), 2, "new-worker")
        assert new is not None and new.id == audit
        return audit

    audit = run(with_db(ns_empty_db, verify))
    # Assert the original exact 13 -> 14 transition separately, then verify
    # later forward migrations preserve both already-claimed queue kinds.
    report = run(migrate.migrate(ns_empty_db.owner_secret, APP_VERSION, files))
    assert report.applied == tuple(f.version for f in files if f.version > "0014_audit_export_kind")

    async def verify_later(db: Database) -> None:
        async with db.in_tenant(tenant) as tx:
            jobs = await tx.fetch(
                "SELECT id,kind,status FROM df.df_jobs WHERE id=ANY($1::uuid[])",
                [query, audit],
            )
        assert {r["id"]: (r["kind"], r["status"]) for r in jobs} == {
            query: ("export_run", "running"),
            audit: ("audit_export_run", "running"),
        }

    run(with_db(ns_empty_db, verify_later))
