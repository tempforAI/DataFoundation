"""Actual synthetic native profiles/trials and owner-only reserved AI draft.

No product activation, real source reader, external model, rule acceptance or
global quality state. Native source rows/metadata are synthetic only.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from datafoundation.ai.pipeline_suggestions import SuggestionInvalid
from datafoundation.ai.quality_draft import (
    _finish_draft,
    prepare_quality_draft,
    run_reserved_quality_draft,
    verify_quality_draft_metadata,
)
from datafoundation.config import Secret
from datafoundation.engine.lake_mount import (
    initialize_reserved_local_lake,
    open_reserved_local_lake,
    open_reserved_readonly_worker_lake,
)
from datafoundation.engine.lake_quality_profile import profile_and_trial
from datafoundation.engine.lake_sync_append import capture_unique_raw_target
from datafoundation.engine.lake_sync_full import replace_reserved_full
from datafoundation.jobs import queue
from datafoundation.policy.decision import ColumnSpec
from datafoundation.store import Database
from datafoundation.store.lake_catalog import LakeCatalogIdentity
from datafoundation.store.lake_prepare import prepare_local_lake
from datafoundation.store.lake_provision import provision_local_catalog
from datafoundation.tenancy.principal import resolve_session
from tests.live.engine.test_lake_native_mount import _settings, _spec
from tests.live.engine.test_lake_quality import _job_spec
from tests.live.store.test_lake_provision_live import _drop_roles, _logging_policy, _seed
from tests.pipeline.test_sync_definition import ENTRY, PRINCIPAL, A, B, define
from tests.support.env import random_key
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import meta_cluster, migrated_db, with_db  # noqa: F401
from tests.support.tenants import ensure_test_pair, new_member

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_reserved_real_profile_draft_no_sensitive_projection_or_auto_rule(
    request: pytest.FixtureRequest,
    tmp_path: Path,
) -> None:
    meta: MetaDb = request.getfixturevalue("migrated_db")
    ext = Path(os.environ.get("DF_TEST_ENGINE_EXT_DIR", "/opt/df/duckdb_extensions")).resolve()
    if not ext.is_dir():
        if os.environ.get("DF_TEST_GATE") == "1":
            pytest.fail("locked native lake extension fixture missing")
        pytest.skip("locked native lake extension fixture missing")
    master = Secret(random_key())
    tenant, b, c, dataset, source, source_dataset, sync, sync_run = (uuid4() for _ in range(8))
    identity = LakeCatalogIdentity(tenant)
    settings = _settings(meta, master, ca=os.environ.get("DF_TEST_SYNTHETIC_LAKE_CA"))
    for area in ("lake", "files"):
        (tmp_path / area / str(tenant)).mkdir(parents=True, mode=0o700)
    extra = tuple(
        ColumnSpec(uuid4(), name, name, "VARCHAR", sensitivity, semantic_type="code")
        for name, sensitivity in (
            ("masked_code", "masked"),
            ("secret_code", "secret"),
            ("pending_code", "internal"),
            ("suspected_code", "internal"),
        )
    )
    definition = define(
        {"target_name": "profile_rows", "mode": "full"},
        entry=replace(
            ENTRY,
            dataset=replace(
                ENTRY.dataset, tenant_id=tenant, columns=(*ENTRY.dataset.columns, *extra)
            ),
        ),
        owner=replace(PRINCIPAL, tenant_id=tenant),
        eligible=frozenset({A, B, *(col.id for col in extra)}),
    )

    async def body(db: Database) -> None:
        await _logging_policy(meta)
        await _seed(meta, master, tenant, b, c)
        await ensure_test_pair(db)
        owner = await new_member(db, tenant, identity="owner")
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                """INSERT INTO df.zens_installations
                   (tenant_id,installation_id,service_account_id,status)
                   VALUES($1,$2,$3,'active')""",
                tenant,
                uuid4(),
                uuid4(),
            )
            await tx.execute(
                """INSERT INTO df.org_snapshots(tenant_id,authz_version,timezone,generated_at)
                   VALUES($1,1,'UTC',clock_timestamp())""",
                tenant,
            )
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp() "
                "WHERE id=$1",
                tenant,
            )
        try:
            result = await provision_local_catalog(
                meta.owner_secret,
                runtime_db=db,
                master_key=master,
                tenant_id=tenant,
                explicit_operator_request=True,
            )
            assert result.status == "provisioning"
            material = await prepare_local_lake(
                db, settings, tenant, intent="initialize", reserved_native_test=True
            )
            await initialize_reserved_local_lake(_spec(tmp_path, ext, tenant), material)
            await meta.owner_fetch(
                "UPDATE df.tenant_lake_catalogs SET status='active',"
                "provisioned_at=clock_timestamp() WHERE tenant_id=$1 RETURNING tenant_id",
                tenant,
            )
            material = await prepare_local_lake(
                db, settings, tenant, intent="open", reserved_native_test=True
            )
            async with open_reserved_local_lake(_spec(tmp_path, ext, tenant), material) as con:
                con.execute("CREATE SCHEMA lake.raw")
                con.execute(
                    "CREATE TABLE lake.raw.profile_rows(id BIGINT,amount DECIMAL(12,2),"
                    "masked_code VARCHAR,secret_code VARCHAR,pending_code VARCHAR,"
                    "suspected_code VARCHAR,"
                    "_df_loaded_at TIMESTAMPTZ,_df_run_id UUID)"
                )
                target = capture_unique_raw_target(
                    con, tenant_id=tenant, dataset_id=dataset, name="profile_rows"
                )
                witness = replace_reserved_full(
                    con,
                    target,
                    definition,
                    tuple(
                        (
                            i,
                            Decimal("1000.00") if i == 1001 else Decimal("1.00"),
                            "fixture-mask",
                            "fixture-secret",
                            "fixture-pending",
                            "fixture-suspected",
                        )
                        for i in range(1, 1002)
                    ),
                    sync_id=sync,
                    run_id=sync_run,
                    eof=True,
                )
                assert witness is not None and witness.commit.current_rows == 1001
            physical = {
                "native_identity": {
                    "schema_id": target.schema_id,
                    "table_id": target.table_id,
                    "table_uuid": str(target.table_uuid),
                }
            }
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """INSERT INTO df.sources(id,tenant_id,key,name,type,max_concurrency,owner_id)
                       VALUES($1,$2,'fixture','fixture','postgresql',1,$3)""",
                    source,
                    tenant,
                    owner.user_id,
                )
                await tx.execute(
                    """INSERT INTO df.datasets(id,tenant_id,space,name,kind,origin,
                                source_id,owner_id)
                       VALUES($1,$2,'fixture','source_rows','federated','table',$3,$4)""",
                    source_dataset,
                    tenant,
                    source,
                    owner.user_id,
                )
                await tx.execute(
                    """INSERT INTO df.datasets(id,tenant_id,space,name,kind,storage,origin,owner_id,
                                physical,last_snapshot_id,primary_key)
                       VALUES($1,$2,'raw','profile_rows','lake','ducklake','sync',$3,$4::jsonb,$5,
                              ARRAY['id'])""",
                    dataset,
                    tenant,
                    owner.user_id,
                    json.dumps(physical),
                    witness.snapshot_id,
                )
                for ordinal, (
                    name,
                    logical,
                    engine,
                    semantic,
                    sensitivity,
                    pending,
                    suspected,
                ) in enumerate(
                    (
                        ("id", "integer", "BIGINT", "code", "public", False, False),
                        (
                            "amount",
                            "decimal(12,2)",
                            "DECIMAL(12,2)",
                            "money",
                            "internal",
                            False,
                            False,
                        ),
                        ("masked_code", "string", "VARCHAR", "code", "masked", False, False),
                        ("secret_code", "string", "VARCHAR", "code", "secret", False, False),
                        ("pending_code", "string", "VARCHAR", "code", "internal", True, False),
                        ("suspected_code", "string", "VARCHAR", "code", "internal", False, True),
                    ),
                    1,
                ):
                    await tx.execute(
                        """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                                   logical_type,engine_type,semantic_type,sensitivity,
                                   sensitivity_pending,suspected_credential)
                           VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)""",
                        uuid4(),
                        tenant,
                        dataset,
                        ordinal,
                        name,
                        logical,
                        engine,
                        semantic,
                        sensitivity,
                        pending,
                        suspected,
                    )
                await tx.execute(
                    """INSERT INTO df.syncs(id,tenant_id,name,source_dataset_id,target_name,
                               target_dataset_id,mode,schedule,owner_id,last_run_id)
                       VALUES($1,$2,'fixture',$3,'profile_rows',$4,'full',
                              '{"type":"manual"}',$5,$6)""",
                    sync,
                    tenant,
                    source_dataset,
                    dataset,
                    owner.user_id,
                    sync_run,
                )
                await tx.execute(
                    """INSERT INTO df.sync_runs(id,tenant_id,sync_id,trigger,status,mode,
                               snapshot_ids,rows_read,rows_inserted,finished_at)
                       VALUES($1,$2,$3,'manual','succeeded','full',ARRAY[$4]::bigint[],$5,$5,
                              clock_timestamp())""",
                    sync_run,
                    tenant,
                    sync,
                    witness.snapshot_id,
                    witness.commit.current_rows,
                )
                await tx.execute(
                    """INSERT INTO df.quality_rules(tenant_id,dataset_id,name,type,params,
                                     severity,run_on,owner_id)
                       VALUES($1,$2,'existing id check','not_null','{"column":"id"}',
                              'warn','manual',$3)""",
                    tenant,
                    dataset,
                    owner.user_id,
                )
            principal = await resolve_session(db, owner.token)

            async def claim() -> tuple[queue.Job, UUID]:
                draft = uuid4()
                async with db.in_tenant(tenant) as tx:
                    row = await tx.fetchrow(
                        """SELECT d.updated_at,d.last_snapshot_id,t.policy_version,
                                   t.org_authz_version
                              FROM df.datasets d JOIN df.tenants t ON t.id=d.tenant_id
                             WHERE d.id=$1""",
                        dataset,
                    )
                    assert row is not None
                    safe_input = {
                        "dataset_id": str(dataset),
                        "dataset_updated_at": row["updated_at"].isoformat(),
                        "snapshot_id": row["last_snapshot_id"],
                        "policy_version": row["policy_version"],
                        "org_authz_version": row["org_authz_version"],
                    }
                    id_ = await queue.enqueue(
                        tx,
                        tenant_id=tenant,
                        kind="ai_quality_suggest",
                        target_id=dataset,
                        idempotency_key=f"profile-fixture:{draft}",
                        requested_by=owner.user_id,
                        payload={
                            **safe_input,
                            "session_id": str(principal.session_id),
                            "draft_id": str(draft),
                        },
                    )
                    assert id_ is not None
                    await tx.execute(
                        """INSERT INTO df.ai_drafts(id,tenant_id,kind,owner_id,input,status,
                                                    job_id,expires_at)
                           VALUES($1,$2,'quality_rules',$3,$4::jsonb,'running',$5,
                                  statement_timestamp()+interval '7 days')""",
                        draft,
                        tenant,
                        owner.user_id,
                        json.dumps(safe_input),
                        id_,
                    )
                job = await queue.claim(
                    db, ["ai_quality_suggest"], 8, "quality-profile-" + uuid4().hex
                )
                assert job is not None and job.id == id_
                return job, draft

            job, draft = await claim()
            before = await prepare_quality_draft(db, job)
            assert {col.name for col in before.dataset.columns} == {"id", "amount"}
            assert (
                await run_reserved_quality_draft(db, settings, _job_spec(tmp_path, ext, job), job)
                == draft
            )
            async with db.in_tenant(tenant) as tx:
                result_row = await tx.fetchrow(
                    "SELECT status,content::text,checks::text,provider,model "
                    "FROM df.ai_drafts WHERE id=$1",
                    draft,
                )
                assert result_row is not None and result_row["status"] == "pending"
                assert result_row["provider"] == result_row["model"] == ""
                content = json.loads(result_row["content"])
                checks = json.loads(result_row["checks"])
                assert {r["type"] for r in content["rules"]} == {"unique", "range"}
                assert len(checks["trials"]) == 2
                by_type = {r["type"]: checks["trials"][i] for i, r in enumerate(content["rules"])}
                assert by_type["unique"]["violations"] == 0 and by_type["unique"]["total"] == 1001
                assert by_type["range"]["violations"] == 1 and by_type["range"]["total"] == 1001
                assert all(x["review_required"] for x in checks["trials"])
                for sensitive in (
                    "masked_code",
                    "secret_code",
                    "pending_code",
                    "suspected_code",
                    "fixture-mask",
                    "fixture-secret",
                    "fixture-pending",
                    "fixture-suspected",
                ):
                    assert (
                        sensitive not in result_row["content"]
                        and sensitive not in result_row["checks"]
                    )
                assert await tx.fetchval("SELECT count(*) FROM df.quality_rules") == 1
                assert await tx.fetchval("SELECT count(*) FROM df.quality_results") == 0
                assert (
                    await tx.fetchval("SELECT quality_status FROM df.datasets WHERE id=$1", dataset)
                    == "unknown"
                )
                assert (
                    await tx.fetchval("SELECT status FROM df.df_jobs WHERE id=$1", job.id) == "done"
                )

            # Actual terminal owner-only metadata proof; no content route.
            terminal = await verify_quality_draft_metadata(db, principal, draft)
            assert terminal.plan.draft_id == draft
            assert len(terminal.content_sha256) == 64
            peer = await new_member(db, tenant, identity="owner")
            with pytest.raises(SuggestionInvalid):
                await verify_quality_draft_metadata(
                    db, await resolve_session(db, peer.token), draft
                )
            with pytest.raises(SuggestionInvalid):
                await verify_quality_draft_metadata(db, principal, uuid4())
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.ai_drafts SET content=jsonb_set(content,'{rules}','[]') WHERE id=$1",
                    draft,
                )
            with pytest.raises(SuggestionInvalid):
                await verify_quality_draft_metadata(db, principal, draft)
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.ai_drafts SET content=$2::jsonb WHERE id=$1",
                    draft,
                    json.dumps(content),
                )
            assert (
                await verify_quality_draft_metadata(db, principal, draft)
            ).content_sha256 == terminal.content_sha256

            raced, raced_draft = await claim()
            before = await prepare_quality_draft(db, raced)
            material = await prepare_local_lake(
                db, settings, tenant, intent="open", reserved_native_test=True
            )
            async with open_reserved_readonly_worker_lake(
                _job_spec(tmp_path, ext, raced), material
            ) as con:
                evidence = await profile_and_trial(con, before)
                assert len(evidence.rules) == 2
            # Real permission/column-review change after native close. The
            # prior authorized profile cannot be persisted under new policy.
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.dataset_columns SET sensitivity_pending=true "
                    "WHERE dataset_id=$1 AND name='amount'",
                    dataset,
                )
                await tx.execute(
                    "UPDATE df.tenants SET policy_version=policy_version+1 where id=$1", tenant
                )
            with pytest.raises(SuggestionInvalid):
                await _finish_draft(db, raced, before, evidence)
            with pytest.raises(SuggestionInvalid):
                await verify_quality_draft_metadata(db, principal, draft)
            async with db.in_tenant(tenant) as tx:
                assert await tx.fetchval(
                    "SELECT content IS NULL FROM df.ai_drafts WHERE id=$1", raced_draft
                )
                assert await tx.fetchval("SELECT count(*) FROM df.quality_rules") == 1
        finally:
            await _drop_roles(meta, identity)

    run(with_db(meta, body))
