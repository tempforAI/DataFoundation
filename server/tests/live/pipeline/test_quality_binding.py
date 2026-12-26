"""Real PG quality metadata and unavailable terminal boundary, not native lake proof."""

from __future__ import annotations

from dataclasses import replace
from uuid import UUID, uuid4

import pytest

from datafoundation.jobs import queue
from datafoundation.pipeline.quality_binding import prepare_quality, record_unavailable
from datafoundation.pipeline.quality_result import QualityInvalid
from datafoundation.store import Database, migrate
from datafoundation.store.errors import StoreError
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import APP_VERSION, with_db
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


async def _seed(db: Database) -> tuple[UUID, UUID, UUID, UUID]:
    tenant = await new_tenant(db)
    owner = await new_member(db, tenant, identity="owner")
    dataset, rule = uuid4(), uuid4()
    async with db.in_tenant(tenant) as tx:
        await tx.execute(
            """UPDATE df.tenants SET lake_enabled=true,org_authz_version=1,
                      org_synced_at=clock_timestamp() WHERE id=$1""",
            tenant,
        )
        await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        await tx.execute(
            """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id,
                        last_snapshot_id)
               VALUES($1,$2,'raw','orders','lake','ducklake','sync',$3,7)""",
            dataset,
            tenant,
            owner.user_id,
        )
        await tx.execute(
            """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                       logical_type,engine_type,sensitivity)
               VALUES($1,$2,$3,1,'amount','integer','BIGINT','public')""",
            uuid4(),
            tenant,
            dataset,
        )
        await tx.execute(
            """INSERT INTO df.quality_rules(id,tenant_id,dataset_id,name,type,params,
                       severity,run_on,owner_id)
               VALUES($1,$2,$3,'check amount','not_null','{"column":"amount"}',
                      'block','manual',$4)""",
            rule,
            tenant,
            dataset,
            owner.user_id,
        )
    return tenant, dataset, rule, owner.user_id


async def _claim(db: Database, tenant: UUID, dataset: UUID, rule: UUID, user: UUID) -> queue.Job:
    async with db.in_tenant(tenant) as tx:
        row = await tx.fetchrow(
            """SELECT d.updated_at AS dataset_updated_at,r.updated_at AS rule_updated_at,
                      d.last_snapshot_id,t.policy_version,t.org_authz_version
                 FROM df.datasets d JOIN df.quality_rules r ON r.dataset_id=d.id
                 JOIN df.tenants t ON t.id=d.tenant_id WHERE d.id=$1 AND r.id=$2""",
            dataset,
            rule,
        )
        assert row is not None
        id_ = await queue.enqueue(
            tx,
            tenant_id=tenant,
            kind="quality_check",
            target_id=rule,
            requested_by=user,
            idempotency_key=f"quality-test:{uuid4()}",
            payload={
                "rule_id": str(rule),
                "dataset_id": str(dataset),
                "snapshot_id": row["last_snapshot_id"],
                "rule_updated_at": row["rule_updated_at"].isoformat(),
                "dataset_updated_at": row["dataset_updated_at"].isoformat(),
                "policy_version": row["policy_version"],
                "org_authz_version": row["org_authz_version"],
            },
            max_attempts=3,
        )
    job = await queue.claim(db, ["quality_check"], 32, "quality-test-" + uuid4().hex)
    assert job is not None and job.id == id_
    return job


def test_forward_quality_binding_preserves_old_result(ns_empty_db: MetaDb) -> None:
    files = [m for m in migrate.load_migrations() if m.version <= "0019_quality_binding"]
    assert files[-1].version == "0019_quality_binding" and files[-2].version.startswith("0018_")

    async def body() -> None:
        await migrate.migrate(ns_empty_db.owner_secret, APP_VERSION, files[:-1])
        tenant, dataset, rule, _ = await with_db(ns_empty_db, _seed)
        legacy = uuid4()

        async def old(db: Database) -> None:
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """INSERT INTO df.quality_results(id,tenant_id,rule_id,dataset_id,snapshot_id,
                           status,violations,total,ratio,sample_keys,started_at,finished_at)
                       VALUES($1,$2,$3,$4,7,'pass',0,12,0,'[123]',clock_timestamp(),
                              clock_timestamp())""",
                    legacy,
                    tenant,
                    rule,
                    dataset,
                )

        await with_db(ns_empty_db, old)
        before = await ns_empty_db.owner_fetch(
            """SELECT id,tenant_id,rule_id,dataset_id,snapshot_id,status,violations,total,
                      ratio,sample_keys::text,started_at,finished_at FROM df.quality_results"""
        )
        report = await migrate.migrate(ns_empty_db.owner_secret, APP_VERSION, files)
        assert report.applied == ("0019_quality_binding",)
        after = await ns_empty_db.owner_fetch(
            """SELECT id,tenant_id,rule_id,dataset_id,snapshot_id,status,violations,total,
                      ratio,sample_keys::text,started_at,finished_at FROM df.quality_results"""
        )
        assert before == after
        assert (
            await ns_empty_db.owner_fetch(
                """SELECT num_nonnulls(binding_version,bound_dataset_id,rule_updated_at,
                      dataset_updated_at,
                      policy_version,org_authz_version,job_attempt,binding_sha256,
                      source_identity_sha256) AS n FROM df.quality_results"""
            )
        )[0]["n"] == 0

    run(body())


def test_current_binding_and_atomic_error_terminal(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant, dataset, rule, owner = await _seed(db)
        other = await new_tenant(db)
        job = await _claim(db, tenant, dataset, rule, owner)
        prepared = await prepare_quality(db, job)
        assert prepared.binding.snapshot_id == 7 and prepared.binding.owner_id == owner
        assert prepared.plan.query.datasets == ("raw.orders",)
        with pytest.raises(QualityInvalid):
            await prepare_quality(db, replace(job, tenant_id=other))
        with pytest.raises(QualityInvalid):
            await prepare_quality(db, replace(job, locked_by="wrong-worker"))
        with pytest.raises(QualityInvalid):
            await prepare_quality(db, replace(job, payload={**job.payload, "snapshot_id": 8}))
        # Reject new partial bindings directly at the real schema boundary.
        with pytest.raises(StoreError):
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """INSERT INTO df.quality_results(tenant_id,rule_id,dataset_id,status,
                        started_at,finished_at,binding_version)
                       VALUES($1,$2,$3,'pass',clock_timestamp(),clock_timestamp(),1)""",
                    tenant,
                    rule,
                    dataset,
                )
        # Complete-looking error bound to the wrong dataset ID is blocked by
        # the new nullable composite FK; an unproved PASS is also rejected.
        for wrong_dataset, status, source_code in (
            (uuid4(), "error", "quality_source_unavailable"),
            (dataset, "pass", ""),
        ):
            with pytest.raises(StoreError):
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        """INSERT INTO df.quality_results(tenant_id,rule_id,dataset_id,
                                   bound_dataset_id,snapshot_id,status,duration_ms,job_id,
                                   started_at,finished_at,binding_version,rule_updated_at,
                                   dataset_updated_at,policy_version,org_authz_version,
                                   job_attempt,binding_sha256,error_code,violations,total)
                           VALUES($1,$2,$3,$3,7,$4,0,$5,clock_timestamp(),clock_timestamp(),
                                  1,clock_timestamp(),clock_timestamp(),0,1,1,$6,$7,
                                  CASE WHEN $4='pass' THEN 0 END,
                                  CASE WHEN $4='pass' THEN 1 END)""",
                        tenant,
                        rule,
                        wrong_dataset,
                        status,
                        job.id,
                        "a" * 64,
                        source_code,
                    )
        # Real metadata transaction rollback: failed terminal statement may not
        # leave a result in the database. A synthetic PG CHECK rejects this
        # one target/job while allowing all existing running rows.
        await migrated_db.super_execute(
            "ALTER TABLE df.df_jobs ADD CONSTRAINT test_quality_terminal "
            "CHECK (kind<>'quality_check' OR status<>'failed') NOT VALID"
        )
        try:
            with pytest.raises(StoreError):
                await record_unavailable(db, job, prepared)
            async with db.in_tenant(tenant) as tx:
                assert await tx.fetchval("SELECT count(*) FROM df.quality_results") == 0
                assert (
                    await tx.fetchval("SELECT status FROM df.df_jobs WHERE id=$1", job.id)
                    == "running"
                )
        finally:
            await migrated_db.super_execute(
                "ALTER TABLE df.df_jobs DROP CONSTRAINT test_quality_terminal"
            )
        result = await record_unavailable(db, job, prepared)
        async with db.in_tenant(tenant) as tx:
            row = await tx.fetchrow(
                """SELECT r.status,r.error_code,r.source_identity_sha256,r.binding_version,
                          r.snapshot_id,r.violations,j.status AS job_status
                     FROM df.quality_results r JOIN df.df_jobs j ON j.id=r.job_id
                     WHERE r.id=$1""",
                result,
            )
            assert row is not None
            assert tuple(row.values()) == (
                "error",
                "quality_source_unavailable",
                None,
                1,
                7,
                None,
                "failed",
            )
            assert (
                await tx.fetchval("SELECT quality_status FROM df.datasets WHERE id=$1", dataset)
                == "unknown"
            )
        async with db.in_tenant(other) as tx:
            assert await tx.fetchval("SELECT count(*) FROM df.quality_results") == 0
        with pytest.raises(QualityInvalid):
            await record_unavailable(db, job, prepared)

    run(with_db(migrated_db, body))


def test_rule_dataset_version_revocation_and_cancel_refuse(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant, dataset, rule, owner = await _seed(db)
        first = await _claim(db, tenant, dataset, rule, owner)
        bound = await prepare_quality(db, first)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                'UPDATE df.quality_rules SET params=\'{"column":"amount"}\','
                "updated_at=clock_timestamp() WHERE id=$1",
                rule,
            )
        with pytest.raises(QualityInvalid):
            await record_unavailable(db, first, bound)
        next_job = await _claim(db, tenant, dataset, rule, owner)
        bound = await prepare_quality(db, next_job)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.datasets SET last_snapshot_id=8,updated_at=clock_timestamp() "
                "WHERE id=$1",
                dataset,
            )
        with pytest.raises(QualityInvalid):
            await record_unavailable(db, next_job, bound)
        revoked = await _claim(db, tenant, dataset, rule, owner)
        bound = await prepare_quality(db, revoked)
        async with db.in_tenant(tenant) as tx:
            await tx.execute("UPDATE df.org_members SET identity='member' WHERE id=$1", owner)
            await tx.execute(
                "UPDATE df.tenants SET policy_version=policy_version+1 WHERE id=$1", tenant
            )
        with pytest.raises(QualityInvalid):
            await record_unavailable(db, revoked, bound)
        no_right = await _claim(db, tenant, dataset, rule, owner)
        with pytest.raises(QualityInvalid):
            await prepare_quality(db, no_right)
        async with db.in_tenant(tenant) as tx:
            await tx.execute("UPDATE df.org_members SET identity='owner' WHERE id=$1", owner)
        canceled = await _claim(db, tenant, dataset, rule, owner)
        bound = await prepare_quality(db, canceled)
        async with db.in_tenant(tenant) as tx:
            assert await queue.finish(tx, canceled, "canceled")
        with pytest.raises(QualityInvalid):
            await record_unavailable(db, canceled, bound)
        async with db.in_tenant(tenant) as tx:
            assert await tx.fetchval("SELECT count(*) FROM df.quality_results") == 0

    run(with_db(migrated_db, body))


def test_nonowner_actual_query_and_column_authorization(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant, dataset, rule, _owner = await _seed(db)
        member = await new_member(db, tenant)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.feature_grants SET features=ARRAY['df.pipeline.manage'] "
                "WHERE role_key='member'"
            )
            await tx.execute(
                "UPDATE df.quality_rules SET owner_id=$2,updated_at=clock_timestamp() WHERE id=$1",
                rule,
                member.user_id,
            )
        no_query = await _claim(db, tenant, dataset, rule, member.user_id)
        with pytest.raises(QualityInvalid):
            await prepare_quality(db, no_query)
        grant_id = uuid4()
        async with db.in_tenant(tenant) as tx:
            column = await tx.fetchval(
                "SELECT id FROM df.dataset_columns WHERE dataset_id=$1", dataset
            )
            await tx.execute(
                """INSERT INTO df.grants(id,tenant_id,subject_type,subject_ref,resource_type,
                             resource_ref,actions,column_rules)
                   VALUES($1,$2,'member',$3,'dataset',$4,ARRAY['query'],
                          jsonb_build_object($5::text,'hidden'))""",
                grant_id,
                tenant,
                str(member.user_id),
                str(dataset),
                str(column),
            )
            await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
        hidden = await _claim(db, tenant, dataset, rule, member.user_id)
        with pytest.raises(QualityInvalid):
            await prepare_quality(db, hidden)
        async with db.in_tenant(tenant) as tx:
            await tx.execute("UPDATE df.grants SET column_rules=NULL WHERE id=$1", grant_id)
            await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
        visible = await _claim(db, tenant, dataset, rule, member.user_id)
        prepared = await prepare_quality(db, visible)
        assert prepared.binding.owner_id == member.user_id
        assert prepared.plan.query.datasets == ("raw.orders",)
        async with db.in_tenant(tenant) as tx:
            assert await tx.fetchval("SELECT count(*) FROM df.quality_results") == 0

    run(with_db(migrated_db, body))
