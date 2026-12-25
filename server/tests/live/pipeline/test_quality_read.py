"""Scoped current ACL and conservative legacy quality metadata read fixtures.

No HTTP route or deployed lake activation exists. All fixture rows are local
synthetic PostgreSQL metadata; no simulated/native result is claimed as current.
"""

from __future__ import annotations

import json
from uuid import uuid4

import pytest

from datafoundation.config import Role, load_settings
from datafoundation.connect.repository import SourceConflict
from datafoundation.pipeline.quality_binding import _native_binding
from datafoundation.pipeline.quality_read import QualityRead, require_quality_registration
from datafoundation.pipeline.quality_read_models import QualityRuleInput
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Database
from datafoundation.tenancy.principal import resolve_session
from tests.live.pipeline.test_quality_binding import _seed
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_quality_metadata_current_discover_and_detail_guard(migrated_db: MetaDb) -> None:
    async def body(db: Database) -> None:
        tenant, dataset, rule, _ = await _seed(db)
        owner = await new_member(db, tenant, identity="owner")
        viewer = await new_member(db, tenant)
        other = await new_tenant(db)
        foreign = await new_member(db, other, identity="owner")
        absent, wrong_dataset = uuid4(), uuid4()
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """UPDATE df.quality_rules SET type='enum',
                   params='{"column":"amount","values":["private-fixture-value"]}',
                   description='private-fixture-description',updated_at=clock_timestamp()
                   WHERE id=$1""",
                rule,
            )
            await tx.execute(
                "UPDATE df.dataset_columns SET logical_type='string',engine_type='VARCHAR' "
                "WHERE dataset_id=$1",
                dataset,
            )
            # One actual legacy matching row, one wrong legacy dataset row:
            # original 0005 only had the rule FK and permits the latter.
            for target in (dataset, wrong_dataset):
                await tx.execute(
                    """INSERT INTO df.quality_results(tenant_id,rule_id,dataset_id,snapshot_id,
                               status,violations,total,ratio,sample_keys,started_at,finished_at)
                       VALUES($1,$2,$3,7,'fail',1,2,0.5,'["private-fixture-sample"]',
                              clock_timestamp(),clock_timestamp())""",
                    tenant,
                    rule,
                    target,
                )
        # Same global RLS/auth freshness as production session resolver.
        async with db.in_tenant(other) as tx:
            await tx.execute("UPDATE df.tenants SET org_authz_version=1 WHERE id=$1", other)
            await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        owner_p = await resolve_session(db, owner.token)
        viewer_p = await resolve_session(db, viewer.token)
        foreign_p = await resolve_session(db, foreign.token)
        service = QualityRead(db)
        for actor, target in ((viewer_p, rule), (foreign_p, rule), (owner_p, absent)):
            with pytest.raises(SourceConflict, match="quality_rule_not_found"):
                await service.rule(actor, target)
        full = await service.rule(owner_p, rule)
        assert not full.details_redacted and full.params == {
            "column": "amount",
            "values": ["private-fixture-value"],
        }
        owner_history = await service.results(owner_p, dataset)
        assert owner_history.total == 1 and len(owner_history.items) == 1
        encoded = owner_history.model_dump_json()
        assert "private-fixture-sample" not in encoded
        assert (
            "violations" not in encoded
            and "status" not in encoded
            and "source_identity" not in encoded
        )
        grant = uuid4()
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.grants(id,tenant_id,subject_type,subject_ref,resource_type,
                             resource_ref,actions)
                   VALUES($1,$2,'member',$3,'dataset',$4,ARRAY['discover'])""",
                grant,
                tenant,
                str(viewer.user_id),
                str(dataset),
            )
            await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
        basic = await service.rule(viewer_p, rule)
        assert basic.details_redacted and basic.params is None and basic.description is None
        assert basic.threshold is None and basic.schedule is None
        assert "private-fixture" not in basic.model_dump_json()
        page = await service.rules(viewer_p, dataset, limit=1)
        assert page.total == 1 and page.items == [basic]
        assert (await service.results(viewer_p, dataset)).total == 1

        # Current query is restricted by row or referenced column: still no
        # rule params or enum values. Only a current unrestricted grant works.
        async with db.in_tenant(tenant) as tx:
            column = await tx.fetchval(
                "SELECT id FROM df.dataset_columns WHERE dataset_id=$1", dataset
            )
            await tx.execute(
                """UPDATE df.grants SET actions=ARRAY['query'],
                          column_rules=jsonb_build_object($2::text,'mask') WHERE id=$1""",
                grant,
                str(column),
            )
            await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
        assert (await service.rule(viewer_p, rule)).details_redacted
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.grants SET column_rules=NULL,row_filter=$2::jsonb WHERE id=$1",
                grant,
                json.dumps({"col": str(column), "op": "eq", "value": "visible"}),
            )
            await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
        assert (await service.rule(viewer_p, rule)).details_redacted
        async with db.in_tenant(tenant) as tx:
            await tx.execute("UPDATE df.grants SET row_filter=NULL WHERE id=$1", grant)
            await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
        assert (await service.rule(viewer_p, rule)).params == full.params
        async with db.in_tenant(tenant) as tx:
            await tx.execute("DELETE FROM df.grants WHERE id=$1", grant)
            await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1")
        with pytest.raises(SourceConflict, match="quality_rule_not_found"):
            await service.rule(viewer_p, rule)

    run(with_db(migrated_db, body))


def test_legacy_active_label_cannot_open_registration(migrated_db: MetaDb) -> None:
    settings = load_settings(
        base_env(
            db_url=migrated_db.app_dsn,
            admin_url=migrated_db.owner_dsn,
            DF_TIER="2",
            DF_JOBS_EMBEDDED="false",
        ),
        Role.SERVER,
        phase=2,
    )

    async def body(db: Database) -> None:
        tenant, dataset, _rule, _owner = await _seed(db)
        member = await new_member(db, tenant, identity="owner")
        outsider = await new_member(db, tenant)
        actor = await resolve_session(db, member.token)
        viewer = await resolve_session(db, outsider.token)
        request = QualityRuleInput(
            dataset_id=dataset,
            name="candidate",
            type="not_null",
            params={"column": "amount"},
            run_on="manual",
        )
        with pytest.raises(SourceConflict, match="quality_rule_not_found"):
            await require_quality_registration(db, settings, viewer, request)
        with pytest.raises(SourceConflict, match="lake_not_enabled"):
            await require_quality_registration(db, settings, actor, request)
        # Deliberately synthetic legacy catalog active label and plausible target
        # UUID. They are not actual activation or native source proof.
        await migrated_db.owner_fetch(
            """INSERT INTO df.tenant_lake_catalogs(
                  tenant_id,metadata_schema,db_role,data_path,storage,status,provisioned_at)
               VALUES($1,$2,$3,$4,'local','active',clock_timestamp()) RETURNING tenant_id""",
            tenant,
            "lake_" + tenant.hex,
            "df_lake_" + tenant.hex,
            f"/data/lake/{tenant}/",
        )
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.datasets SET physical=$2::jsonb WHERE id=$1",
                dataset,
                json.dumps(
                    {
                        "native_identity": {
                            "schema_id": 1,
                            "table_id": 2,
                            "table_uuid": str(uuid4()),
                        }
                    }
                ),
            )
            # All metadata preconditions can be made to look present in a
            # synthetic fixture. This is deliberately NOT a native witness.
            source, source_dataset, sync, sync_run = (uuid4() for _ in range(4))
            await tx.execute(
                """INSERT INTO df.sources(id,tenant_id,key,name,type,max_concurrency,owner_id)
                   VALUES($1,$2,'fixture','fixture','postgresql',1,$3)""",
                source,
                tenant,
                member.user_id,
            )
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,origin,
                                source_id,owner_id)
                   VALUES($1,$2,'fixture','source_rows','federated','table',$3,$4)""",
                source_dataset,
                tenant,
                source,
                member.user_id,
            )
            await tx.execute(
                """INSERT INTO df.syncs(id,tenant_id,name,source_dataset_id,target_name,
                           target_dataset_id,mode,schedule,owner_id,last_run_id)
                   VALUES($1,$2,'fixture',$3,'orders',$4,'full',
                          '{"type":"manual"}',$5,$6)""",
                sync,
                tenant,
                source_dataset,
                dataset,
                member.user_id,
                sync_run,
            )
            await tx.execute(
                """INSERT INTO df.sync_runs(id,tenant_id,sync_id,trigger,status,mode,
                           snapshot_ids,finished_at)
                   VALUES($1,$2,$3,'manual','succeeded','full',ARRAY[7]::bigint[],clock_timestamp())""",
                sync_run,
                tenant,
                sync,
            )
            snap = await load_snapshot_tx(
                tx, tenant, member.user_id, "web", dataset_ids=frozenset({dataset})
            )
            assert len(snap.datasets) == 1
            raw = await tx.fetchval("SELECT physical::text FROM df.datasets WHERE id=$1", dataset)
            assert await _native_binding(tx, snap.datasets[0], raw, "sync", 7) is not None
        with pytest.raises(SourceConflict, match="lake_not_enabled"):
            await require_quality_registration(db, settings, actor, request)
        async with db.in_tenant(tenant) as tx:
            assert await tx.fetchval("SELECT count(*) FROM df.quality_rules") == 1
            assert await tx.fetchval("SELECT count(*) FROM df.df_jobs") == 0

    run(with_db(migrated_db, body))
