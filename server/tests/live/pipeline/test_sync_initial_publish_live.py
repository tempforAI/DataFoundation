"""Actual TLS source/native first publication, only in a synthetic reserve.

The original six owned/never-opened scenarios remain untouched. This test
uses the same actual source discovery, EOF, committed start and true carrier
producer, then verifies the separate reserved terminal metadata transaction.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote
from uuid import UUID, uuid4

import asyncpg
import pytest

from datafoundation.clock import SYSTEM_CLOCK
from datafoundation.config import Role, Secret, load_settings
from datafoundation.connect import postgres, postgres_attach, postgres_guard, service
from datafoundation.connect.discovery import register_discovery
from datafoundation.connect.egress import EgressPolicy, PinnedTarget
from datafoundation.connect.source import DatabaseSource, PostgresConfig
from datafoundation.engine import worker_postgres
from datafoundation.engine.lake_mount import (
    initialize_reserved_local_lake,
    open_reserved_local_lake,
    open_reserved_readonly_worker_lake,
)
from datafoundation.engine.lake_sync_initial_verify import verify_initial_snapshot
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.jobs import queue
from datafoundation.jobs.errors import LeaseLost
from datafoundation.jobs.queue import Job, claim, enqueue
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.pipeline import sync_existing_full_admission
from datafoundation.pipeline.sync_admission import SyncAdmissionInvalid, prepare_initial_sync_read
from datafoundation.pipeline.sync_definition import SyncDefinition
from datafoundation.pipeline.sync_existing_full_admission import (
    prepare_existing_full_admission,
    verify_existing_full_admission,
)
from datafoundation.pipeline.sync_initial_owned import run_reserved_owned_initial_full
from datafoundation.pipeline.sync_initial_publish import (
    InitialPublicationUnconfirmed,
    publish_reserved_owned_initial,
)
from datafoundation.pipeline.sync_reader import read_initial_sync_source
from datafoundation.policy.service import _bump, delete_grant
from datafoundation.store import Database, Row, Tx
from datafoundation.store.errors import CheckViolation, InsufficientPrivilege
from datafoundation.store.key_epoch import canary_name
from datafoundation.store.lake_catalog import LakeCatalogIdentity
from datafoundation.store.lake_prepare import prepare_local_lake
from datafoundation.store.lake_provision import provision_local_catalog
from datafoundation.store.sealing import CANARY_PLAINTEXT, platform_aad, seal
from datafoundation.tenancy.principal import resolve_session
from tests.live.connect.test_postgres_probe import target as target
from tests.live.engine.test_lake_native_mount import _spec
from tests.live.pipeline.sync_existing_full_cases import (
    exercise_existing_held_prior,
    exercise_existing_prior_observation,
    exercise_existing_source_eof,
)
from tests.live.store.test_lake_provision_live import _drop_roles, _logging_policy
from tests.support.env import base_env, random_key
from tests.support.metadb import MetaDb, run
from tests.support.source_epoch import initialize_source_epoch
from tests.support.tenants import new_member, new_tenant

pytestmark = [pytest.mark.live, pytest.mark.security]


@pytest.mark.parametrize(
    "publish_case",
    [
        "success",
        "existing_full_admission",
        "existing_full_source_eof",
        "existing_full_prior_observation",
        "existing_full_held_prior",
        "terminal_lease_expired",
        "finite_quota",
        "directory_nonunique",
        "broad_grant",
        "receipt_rejected",
        "commit_response_lost",
    ],
)
def test_actual_reserved_initial_publication(
    request: pytest.FixtureRequest,
    migrated_db: MetaDb,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    publish_case: str,
) -> None:
    source_target = cast(
        tuple[PostgresConfig, Secret, EgressPolicy, str, str], request.getfixturevalue("target")
    )
    original, password, policy, _, _ = source_target
    ca_path = os.environ.get("DF_TEST_TLS_CA")
    if not ca_path:
        if os.environ.get("DF_TEST_GATE") == "1":
            pytest.fail("synthetic TLS CA missing")
        pytest.skip("synthetic TLS CA missing")
    config = original.model_copy(
        update={
            "host": "df-source.test.invalid",
            "sslmode": "verify-full",
            "sslrootcert_pem": Path(ca_path).read_text(),
        }
    )

    async def synthetic_pin(_policy: EgressPolicy, host: str, port: int) -> PinnedTarget:
        assert host == config.host and port == config.port
        return PinnedTarget(host, ipaddress.ip_address("127.0.0.1"), port)

    for module in (postgres, service, postgres_attach, postgres_guard):
        monkeypatch.setattr(module, "pin_target", synthetic_pin)
    settings = load_settings(
        base_env(
            db_url=migrated_db.app_dsn
            + "?sslmode=verify-full&sslrootcert="
            + quote(ca_path, safe=""),
            admin_url=migrated_db.owner_dsn,
            DF_MASTER_KEY=random_key(),
            DF_TIER="2",
            DF_JOBS_EMBEDDED="false",
            DF_WORKER_CONCURRENCY="1",
            DF_DB_POOL_SIZE="2",
            DF_ENGINE_MEMORY_BUDGET="1024MiB",
        ),
        Role.WORKER,
        phase=2,
    )

    settings = replace(settings, values={**settings.values, "DF_DATA_DIR": str(tmp_path)})
    # Explicit synthetic finite cgroup fixture. Native production continues
    # to require actual measured deployment resources.
    monkeypatch.setattr(worker_postgres, "measured_memory_limit_bytes", lambda: 2048 * 1024 * 1024)
    worker = WorkerSnapshotSettings.from_settings(
        settings,
        Path(os.environ["DF_TEST_ENGINE_EXT_DIR"]),
        container_limit_mib=2048,
    )

    identities: list[LakeCatalogIdentity] = []

    async def body(db: Database) -> None:
        await initialize_source_epoch(db, settings.master_key)
        tenant = await new_tenant(db)
        owner = await new_member(db, tenant, identity="owner")
        for area in (tmp_path / "files" / str(tenant), tmp_path / "tmp" / "worker" / str(tenant)):
            area.mkdir(parents=True, mode=0o700)
        for area_name in ("lake", "files"):
            (tmp_path / area_name / str(tenant)).mkdir(parents=True, mode=0o700, exist_ok=True)
        async with db.in_tenant(tenant) as tx:
            await tx.execute("UPDATE df.tenants SET lake_enabled=true WHERE id=$1", tenant)
            if publish_case == "finite_quota":
                await tx.execute(
                    "UPDATE df.tenants SET lake_quota_bytes=1000000000 WHERE id=$1", tenant
                )
        await _logging_policy(migrated_db)
        identity = LakeCatalogIdentity(UUID(str(tenant)))
        provision = await provision_local_catalog(
            migrated_db.owner_secret,
            runtime_db=db,
            master_key=settings.master_key,
            tenant_id=tenant,
            explicit_operator_request=True,
        )
        assert provision.status == "provisioning"
        identities.append(identity)
        prepared_lake = await prepare_local_lake(
            db, settings, tenant, intent="initialize", reserved_native_test=True
        )
        await initialize_reserved_local_lake(
            _spec(tmp_path, worker.extension_dir, tenant), prepared_lake
        )
        # Explicit historical synthetic fixture, never product active capability.
        await migrated_db.owner_fetch(
            "UPDATE df.tenant_lake_catalogs SET status='active',provisioned_at=clock_timestamp() "
            "WHERE tenant_id=$1 RETURNING tenant_id",
            tenant,
        )
        prepared_lake = await prepare_local_lake(
            db, settings, tenant, intent="open", reserved_native_test=True
        )
        async with open_reserved_local_lake(
            _spec(tmp_path, worker.extension_dir, tenant), prepared_lake
        ) as con:
            con.execute("CREATE SCHEMA lake.raw")
            if publish_case == "directory_nonunique":
                con.execute("CREATE TABLE lake.raw.unrelated (id INTEGER)")
        # Synthetic owner explicitly establishes actual stable epoch 1
        # before actual source admission for this reserved first publication.
        canary = seal(settings.master_key, CANARY_PLAINTEXT, platform_aad(canary_name(1), 1), 1)
        rows = await migrated_db.owner_fetch(
            """INSERT INTO df.key_epoch_canaries
               (kek_id,version,wrapped_dek,dek_nonce,nonce,ciphertext)
               VALUES(1,1,$1,$2,$3,$4) RETURNING kek_id""",
            canary.wrapped_dek,
            canary.dek_nonce,
            canary.nonce,
            canary.ciphertext,
        )
        assert len(rows) == 1
        rows = await migrated_db.owner_fetch(
            """UPDATE df.key_epoch_state SET phase='stable',active_kek_id=1,generation=2
               WHERE singleton=true AND phase='legacy_unverified'
                 AND generation=1 RETURNING generation"""
        )
        assert len(rows) == 1
        other = await new_tenant(db)
        async with db.in_tenant(tenant) as tx:
            await tx.execute(
                "UPDATE df.tenants SET org_authz_version=1,org_synced_at=clock_timestamp()"
            )
            await tx.execute("UPDATE df.org_snapshots SET synced_at=clock_timestamp()")
        # Only this stricter synthetic first-publication subset rejects every
        # broad grant. The real existing seeded admin grant is intentional;
        # explicitly remove just that fixture grant through the actual policy
        # service for the positive controls, preserving the broad negative.
        async with db.in_tenant(tenant) as tx:
            seed = await tx.fetchrow(
                "SELECT id,version FROM df.grants WHERE subject_type='role' "
                "AND subject_ref='admin' AND resource_type='all'"
            )
        assert seed is not None
        if publish_case != "broad_grant":
            await delete_grant(db, tenant, owner.user_id, seed["id"], seed["version"])
        actor = await resolve_session(db, owner.token)
        svc = service.SourceService(db, settings.master_key, policy)
        source = await svc.create(
            actor,
            DatabaseSource(
                "orders",
                "Synthetic orders",
                "postgresql",
                config,
                max_concurrency=2,
                query_timeout_seconds=10,
            ),
            password,
        )
        assert (await svc.test(actor, source.id)).ok
        await svc.enable(actor, source.id)
        jobs = Registry()
        register_discovery(jobs, settings)
        entry = jobs.get("source_discovery")
        assert entry is not None
        discovery = await claim(db, ("source_discovery",), 2, "synthetic-sync-discovery")
        assert discovery is not None
        discovery_result = await entry.handler(JobContext(db, discovery, SYSTEM_CLOCK))
        assert discovery_result is not None and discovery_result["truncated"] is False
        dataset, id_column, amount_column, sync_id, run_id = (uuid4() for _ in range(5))
        async with db.in_tenant(tenant) as tx:
            source_native_identity = json.loads(
                await tx.fetchval(
                    "SELECT native_identity::text FROM df.source_objects "
                    "WHERE discovery_id=$1 AND object_name='orders'",
                    UUID(discovery.payload["discovery_id"]),
                )
            )
            await tx.execute(
                """INSERT INTO df.datasets(id,tenant_id,space,name,kind,origin,
                    source_id,physical,owner_id)
                VALUES($1,$2,'orders','orders','federated','table',$3,$4::jsonb,$5)""",
                dataset,
                tenant,
                source.id,
                json.dumps(
                    {
                        "schema": "public",
                        "table": "orders",
                        "config_version": 1,
                        "discovery_id": discovery.payload["discovery_id"],
                        "native_identity": source_native_identity,
                    }
                ),
                owner.user_id,
            )
            for idx, (cid, name, logical, dtype) in enumerate(
                (
                    (id_column, "id", "integer", "INTEGER"),
                    (amount_column, "amount", "decimal(12,2)", "DECIMAL(12,2)"),
                ),
                1,
            ):
                await tx.execute(
                    """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                    source_column,logical_type,engine_type,sensitivity)
                    VALUES($1,$2,$3,$4,$5,$5,$6,$7,'public')""",
                    cid,
                    tenant,
                    dataset,
                    idx,
                    name,
                    logical,
                    dtype,
                )
            await tx.execute(
                """INSERT INTO df.syncs(id,tenant_id,name,source_dataset_id,target_name,mode,
                    columns,cursor_spec,schedule,owner_id,chunk_rows)
                    VALUES($1,$2,'Synthetic sync',$3,'raw_orders',$5,'"*"',
                           $6::jsonb,'{"type":"manual"}',$4,10000)""",
                sync_id,
                tenant,
                dataset,
                owner.user_id,
                "full",
                None,
            )
            job_id = await enqueue(
                tx,
                tenant_id=tenant,
                kind="sync_run",
                target_id=sync_id,
                payload={"run_id": str(run_id)},
                idempotency_key=f"synthetic-sync:{run_id}",
            )
            assert job_id is not None
            await tx.execute(
                "INSERT INTO df.sync_runs(id,tenant_id,sync_id,trigger,status"
                ",mode,job_id,started_at)\n                    VALUES($1,$2,$3"
                ",'manual','running',$5,$4,clock_timestamp())",
                run_id,
                tenant,
                sync_id,
                job_id,
                "full",
            )
        claimed = await claim(db, ("sync_run",), 2, "synthetic-sync-reader")
        assert claimed is not None and claimed.id == job_id
        ctx = JobContext(db, claimed, SYSTEM_CLOCK)
        prepared = await prepare_initial_sync_read(ctx, settings)
        assert prepared.definition.source_id == dataset and prepared.binding.source == source.id
        assert prepared.names == ("id", "amount") and prepared.plan.max_rows == 10_000
        assert not prepared.plan.visible_relations and not any(prepared.plan.output_masks)
        read = await read_initial_sync_source(ctx, settings, worker, prepared)
        expected = ((1, Decimal("12.99")), (2, Decimal("22.99")))
        assert tuple(sorted(read.rows, key=lambda row: str(row[0]))) == expected
        assert read.retained_bytes > 0 and read.admission == prepared
        assert not (tmp_path / "tmp" / "worker" / str(tenant) / str(job_id)).exists()
        spec = worker.task(tenant, job_id, preload=("postgres", "ducklake"))
        carrier = await run_reserved_owned_initial_full(ctx, settings, spec, read)
        started, witness = carrier._started.started, carrier._witness
        assert started.input_rows == 2 and witness.commit.current_rows == 2
        assert carrier._owner._mount_close is not None and carrier._owner._control_close is not None
        assert not (tmp_path / "tmp" / "worker" / str(tenant) / str(job_id)).exists()
        original_finish = queue.finish
        actual_terminal_calls = 0

        async def expire_actual_lease(
            tx: Tx,
            job: Job,
            status: str,
            *,
            result: Mapping[str, Any] | None = None,
            error: str = "",
        ) -> bool:
            nonlocal actual_terminal_calls
            actual_terminal_calls += 1
            assert job.id == job_id and status == "done"
            # The actual product transaction has already inserted target,
            # lineage and terminal run; expire its real lease in this same Tx.
            assert (
                await tx.fetchval(
                    "SELECT count(*) FROM df.datasets WHERE id=$1", started.target_dataset_id
                )
                == 1
            )
            assert (
                await tx.fetchval("SELECT status FROM df.sync_runs WHERE id=$1", run_id)
                == "succeeded"
            )
            assert (
                await tx.fetchval(
                    """UPDATE df.df_jobs SET locked_until=clock_timestamp()-interval '1 second'
                   WHERE id=$1 AND status='running' RETURNING id""",
                    job_id,
                )
                == job_id
            )
            actual = await original_finish(tx, job, status, result=result, error=error)
            assert actual is False
            return actual

        corrupt_calls = 0
        lost_commits = 0
        original_tenant = ctx.tenant

        async def corrupt_terminal_summary(
            tx: Tx,
            job: Job,
            status: str,
            *,
            result: Mapping[str, Any] | None = None,
            error: str = "",
        ) -> bool:
            nonlocal corrupt_calls
            written = await original_finish(tx, job, status, result=result, error=error)
            assert written is True and job.id == job_id and status == "done"
            # Real terminal update succeeded in this transaction. Deliberately
            # make its result disagree with the actual audit and receipt.
            assert (
                await tx.execute(
                    """UPDATE df.df_jobs SET result=jsonb_set(result,'{rows}','999'::jsonb)
                       WHERE id=$1 AND status='done'""",
                    job_id,
                )
                == "UPDATE 1"
            )
            corrupt_calls += 1
            return written

        @asynccontextmanager
        async def lose_metadata_response() -> AsyncIterator[Tx]:
            nonlocal lost_commits
            inserted = False
            async with original_tenant() as tx:
                yield tx
                inserted = bool(
                    await tx.fetchval(
                        """SELECT EXISTS(SELECT 1 FROM df.sync_initial_publication_receipts
                                         WHERE attempt_id=$1)""",
                        started.id,
                    )
                )
            # The actual original transaction has returned from COMMIT. Only
            # inject response loss here, never replace or mock its DB commit.
            if inserted and lost_commits == 0:
                lost_commits += 1
                raise ConnectionError("synthetic response loss after confirmed DB commit")

        if publish_case == "terminal_lease_expired":
            monkeypatch.setattr(queue, "finish", expire_actual_lease)
        elif publish_case == "receipt_rejected":
            monkeypatch.setattr(queue, "finish", corrupt_terminal_summary)
        elif publish_case == "commit_response_lost":
            monkeypatch.setattr(ctx, "tenant", lose_metadata_response)
        result = None
        if publish_case in {
            "success",
            "existing_full_admission",
            "existing_full_source_eof",
            "existing_full_prior_observation",
            "existing_full_held_prior",
        }:
            result = await publish_reserved_owned_initial(ctx, settings, carrier)
            assert result.target_id == started.target_dataset_id
            assert result.snapshot_id == witness.snapshot_id and result.rows == 2
            assert not result.control_reconciliation_required
        else:
            with pytest.raises(InitialPublicationUnconfirmed):
                await publish_reserved_owned_initial(ctx, settings, carrier)
        assert actual_terminal_calls == (1 if publish_case == "terminal_lease_expired" else 0)
        assert corrupt_calls == (1 if publish_case == "receipt_rejected" else 0)
        assert lost_commits == (1 if publish_case == "commit_response_lost" else 0)
        # Read back later via the real DB API, never through the synthetic
        # caller response wrapper. No receipt observer may initiate a write.
        if publish_case == "commit_response_lost":
            monkeypatch.setattr(ctx, "tenant", original_tenant)
        # The actual one-use permission cannot be used twice, even after a
        # verified metadata rollback or an unavailable directory.
        with pytest.raises(InitialPublicationUnconfirmed):
            await publish_reserved_owned_initial(ctx, settings, carrier)
        assert not (tmp_path / "tmp" / "worker" / str(tenant) / str(job_id)).exists()
        # Dedicated raw ownership is actually returned after this confirmed
        # read-only close: a distinct physical peer obtains the original key.
        peer = await asyncpg.connect(migrated_db.app_dsn)
        try:
            key = carrier._started.plan.key.name
            assert (
                await peer.fetchval("SELECT pg_try_advisory_lock(df.advisory_key($1))", key) is True
            )
            assert (
                await peer.fetchval("SELECT pg_advisory_unlock(df.advisory_key($1))", key) is True
            )
        finally:
            await peer.close()
        async with db.in_tenant(tenant) as tx:
            stored = await tx.fetchrow(
                "SELECT space,name,kind,storage,origin,source_id,physical::te"
                "xt,owner_id,row_estimate,\n                          last_loa"
                "ded_at,last_snapshot_id,quality_status FROM df.datasets WHER"
                "E id=$1",
                started.target_dataset_id,
            )
            srow = await tx.fetchrow(
                "SELECT target_dataset_id,last_run_id,last_success_at FROM df.syncs WHERE id=$1",
                sync_id,
            )
            rrow = await tx.fetchrow(
                "SELECT status,rows_read,rows_inserted,rows_updated,rows_soft"
                "_deleted,cast_failures,\n                          snapshot_i"
                "ds,bytes_written,chunks_done,finished_at,duration_ms\n       "
                "            FROM df.sync_runs WHERE id=$1",
                run_id,
            )
            jrow = await tx.fetchrow(
                "SELECT status,result::text,locked_until FROM df.df_jobs WHERE id=$1", job_id
            )
            usage = await tx.fetchrow(
                "SELECT lake_bytes_used,lake_table_count,usage_updated_at,pol"
                "icy_version FROM df.tenants WHERE id=$1",
                tenant,
            )
            columns = await tx.fetch(
                """SELECT ordinal,name,logical_type,engine_type,sensitivity,is_system,source_column
                   FROM df.dataset_columns WHERE dataset_id=$1 ORDER BY ordinal""",
                started.target_dataset_id,
            )
            edge = await tx.fetch(
                """SELECT from_type,from_id,to_type,to_id,via_type,via_id FROM df.lineage_edges
                   WHERE via_type='sync' AND via_id=$1""",
                str(sync_id),
            )
            lines = await tx.fetch(
                "SELECT to_column,from_column,from_dataset_id,to_dataset_id,k"
                "ind FROM df.lineage_columns\n                   WHERE via_typ"
                "e='sync' AND via_id=$1 ORDER BY to_column",
                str(sync_id),
            )
            audit = await tx.fetch(
                "SELECT actor_kind,detail::text FROM df.audit_log WHERE actio"
                "n='sync.initial_publish' AND target_id=$1",
                str(started.target_dataset_id),
            )
            assert (
                await tx.fetchval(
                    "SELECT count(*) FROM df.sync_initial_attempts WHERE id=$1", started.id
                )
                == 1
            )
            assert srow is not None and rrow is not None and jrow is not None and usage is not None
            if publish_case == "broad_grant":
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.grants WHERE subject_type='role' "
                        "AND subject_ref='admin' AND resource_type='all'"
                    )
                    == 1
                )
            else:
                assert await tx.fetchval("SELECT count(*) FROM df.grants") == 0
            receipt = await tx.fetchrow(
                """SELECT attempt_id,version,audit_id,native_schema_id,native_table_id,
                          native_table_uuid,snapshot_id,snapshot_time,row_count,file_count,
                          file_bytes,publication_digest,column_shape::text,policy_version,
                          org_authz_version,lake_table_count,lake_bytes_used,published_at,result::text
                   FROM df.sync_initial_publication_receipts WHERE attempt_id=$1""",
                started.id,
            )
            if result is not None or publish_case == "commit_response_lost":
                assert receipt is not None and stored is not None
                assert receipt["attempt_id"] == started.id and receipt["version"] == 1
                assert receipt["native_schema_id"] == witness.target.schema_id
                assert receipt["native_table_id"] == witness.target.table_id
                assert receipt["native_table_uuid"] == witness.target.table_uuid
                assert receipt["snapshot_id"] == witness.snapshot_id
                assert receipt["snapshot_time"] == stored["last_loaded_at"]
                assert receipt["row_count"] == started.input_rows == 2
                assert receipt["file_count"] >= 0 and receipt["file_bytes"] == rrow["bytes_written"]
                assert (
                    receipt["publication_digest"]
                    == json.loads(jrow["result"])["publication_digest"]
                )
                assert json.loads(receipt["result"]) == json.loads(jrow["result"])
                assert receipt["policy_version"] == usage["policy_version"]
                assert receipt["org_authz_version"] == read.admission.owner.authz_version
                assert receipt["lake_table_count"] == usage["lake_table_count"] == 1
                assert (
                    receipt["lake_bytes_used"] == usage["lake_bytes_used"] == receipt["file_bytes"]
                )
                assert receipt["published_at"] == rrow["finished_at"] == usage["usage_updated_at"]
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.audit_log WHERE id=$1 AND detail=$2::jsonb",
                        receipt["audit_id"],
                        receipt["result"],
                    )
                    == 1
                )
                ordered = json.loads(receipt["column_shape"])
                assert len(ordered) == 4
                assert [c[0] for c in ordered] == ["id", "amount", "_df_loaded_at", "_df_run_id"]
                assert [c[6] for c in ordered[:2]] == [
                    str(col.source_id) for col in read.admission.definition.columns
                ]
                assert all(c[5] is True and c[6:] == [None, None] for c in ordered[-2:])
            else:
                assert receipt is None
            if result is not None:
                assert stored is not None
                assert tuple(stored.values())[:6] == (
                    "raw",
                    "raw_orders",
                    "lake",
                    "ducklake",
                    "sync",
                    None,
                )
                assert json.loads(stored["physical"]) == {
                    "native_identity": {
                        "schema_id": witness.target.schema_id,
                        "table_id": witness.target.table_id,
                        "table_uuid": str(witness.target.table_uuid),
                    }
                }
                assert stored["owner_id"] == owner.user_id and stored["row_estimate"] == 2
                assert (
                    stored["last_snapshot_id"] == witness.snapshot_id
                    and stored["quality_status"] == "unknown"
                )
                assert stored["last_loaded_at"] is not None
                assert [tuple(c.values()) for c in columns] == [
                    (1, "id", "integer", "INTEGER", "public", False, "id"),
                    (2, "amount", "decimal(12,2)", "DECIMAL(12,2)", "public", False, "amount"),
                    (3, "_df_loaded_at", "timestamptz", "TIMESTAMPTZ", "secret", True, ""),
                    (4, "_df_run_id", "uuid", "UUID", "secret", True, ""),
                ]
                assert [tuple(e.values()) for e in edge] == [
                    (
                        "dataset",
                        str(dataset),
                        "dataset",
                        str(result.target_id),
                        "sync",
                        str(sync_id),
                    )
                ]
                assert [tuple(c.values()) for c in lines] == [
                    ("amount", "amount", dataset, result.target_id, "direct"),
                    ("id", "id", dataset, result.target_id, "direct"),
                ]
                assert (
                    srow["target_dataset_id"] == result.target_id
                    and srow["last_run_id"] == run_id
                    and srow["last_success_at"] is not None
                )
                assert tuple(rrow.values())[:9] == (
                    "succeeded",
                    2,
                    2,
                    0,
                    0,
                    0,
                    [result.snapshot_id],
                    result.bytes_written,
                    1,
                )
                assert rrow["finished_at"] is not None and rrow["duration_ms"] >= 0
                assert jrow["status"] == "done" and jrow["locked_until"] is None
                summary = json.loads(jrow["result"])
                assert summary["publication_digest"] == result.publication_digest
                assert summary["initial_attempt_id"] == str(started.id) and summary[
                    "target_dataset_id"
                ] == str(result.target_id)
                assert (
                    len(audit) == 1
                    and audit[0]["actor_kind"] == "system"
                    and json.loads(audit[0]["detail"]) == summary
                )
                assert (
                    usage["lake_bytes_used"] == result.bytes_written
                    and usage["lake_table_count"] == 1
                    and usage["usage_updated_at"] is not None
                )
                assert usage["policy_version"] == read.admission.owner.policy_version + 1
                assert await tx.fetchval("SELECT count(*) FROM df.grants") == 0
            elif publish_case == "commit_response_lost":
                # Historical observed commit, NOT a returned publication result
                # or current production native read authorization.
                assert result is None and receipt is not None and stored is not None
                assert stored["row_estimate"] == 2 and stored["quality_status"] == "unknown"
                assert len(columns) == 4 and len(edge) == 1 and len(lines) == 2
                assert len(audit) == 1 and json.loads(audit[0]["detail"]) == json.loads(
                    jrow["result"]
                )
                assert srow["target_dataset_id"] == started.target_dataset_id
                assert srow["last_run_id"] == run_id
                assert tuple(rrow.values())[:9] == (
                    "succeeded",
                    2,
                    2,
                    0,
                    0,
                    0,
                    [witness.snapshot_id],
                    receipt["file_bytes"],
                    1,
                )
                assert jrow["status"] == "done" and jrow["locked_until"] is None
                assert usage["policy_version"] == read.admission.owner.policy_version + 1
            else:
                assert stored is None and not columns and not edge and not lines and not audit
                assert tuple(srow.values()) == (None, None, None)
                assert tuple(rrow.values())[:9] == ("running", 0, 0, 0, 0, 0, [], 0, 0)
                assert rrow["finished_at"] is None and rrow["duration_ms"] is None
                assert jrow["status"] == "running" and jrow["result"] is None
                assert (
                    await tx.fetchval(
                        "SELECT locked_until>=clock_timestamp() FROM df.df_jobs WHERE id=$1", job_id
                    )
                    is True
                )
                assert usage["lake_bytes_used"] == usage["lake_table_count"] == 0
                assert usage["policy_version"] == read.admission.owner.policy_version
        if result is not None or publish_case == "commit_response_lost":
            # Exact old digest/IDs are not sufficient to insert a new receipt
            # after the original transaction. Even the same tenant cannot
            # synthesize another terminal receipt from historical metadata.
            with pytest.raises(CheckViolation):
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        """INSERT INTO df.sync_initial_publication_receipts(
                             tenant_id,attempt_id,audit_id,native_schema_id,native_table_id,
                             native_table_uuid,snapshot_id,snapshot_time,row_count,file_count,
                             file_bytes,publication_digest)
                           SELECT tenant_id,attempt_id,audit_id,native_schema_id,native_table_id,
                                  native_table_uuid,snapshot_id,snapshot_time,row_count,file_count,
                                  file_bytes,publication_digest
                           FROM df.sync_initial_publication_receipts WHERE attempt_id=$1""",
                        started.id,
                    )
            with pytest.raises(InsufficientPrivilege):
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "UPDATE df.sync_initial_publication_receipts SET version=1 "
                        "WHERE attempt_id=$1",
                        started.id,
                    )
            with pytest.raises(InsufficientPrivilege):
                async with db.in_tenant(tenant) as tx:
                    await tx.execute(
                        "DELETE FROM df.sync_initial_publication_receipts WHERE attempt_id=$1",
                        started.id,
                    )
        with pytest.raises((CheckViolation, InsufficientPrivilege)):
            async with db.in_tenant(other) as tx:
                await tx.execute(
                    """INSERT INTO df.sync_initial_publication_receipts(
                          tenant_id,attempt_id,audit_id,native_schema_id,native_table_id,
                          native_table_uuid,snapshot_id,snapshot_time,row_count,file_count,
                          file_bytes,publication_digest)
                       VALUES($1,$2,$3,$4,$5,$6,$7,clock_timestamp(),2,0,0,repeat('d',64))""",
                    tenant,
                    started.id,
                    uuid4(),
                    witness.target.schema_id,
                    witness.target.table_id,
                    witness.target.table_uuid,
                    witness.snapshot_id,
                )
        async with db.in_tenant(other) as tx:
            assert (
                await tx.fetchval(
                    "SELECT count(*) FROM df.sync_initial_publication_receipts WHERE attempt_id=$1",
                    started.id,
                )
                == 0
            )
            assert (
                await tx.fetchval(
                    "SELECT count(*) FROM df.datasets WHERE id=$1", started.target_dataset_id
                )
                == 0
            )
            assert (
                await tx.fetchval(
                    "SELECT count(*) FROM df.sync_initial_attempts WHERE id=$1", started.id
                )
                == 0
            )
        # A real committed native table persists even when publication did NOT
        # happen. Never fabricate native rollback or a new write attempt.
        check = await prepare_local_lake(
            db, settings, tenant, intent="open", reserved_native_test=True
        )
        async with open_reserved_readonly_worker_lake(
            _spec(tmp_path, worker.extension_dir, tenant), check
        ) as con:
            observed = verify_initial_snapshot(
                con, witness, read.admission.definition, sync_id=UUID(str(sync_id))
            )
            assert observed.rows == 2
            assert con.execute(
                "SELECT id,amount FROM lake.raw.raw_orders ORDER BY id"
            ).fetchall() == list(expected)
            if result is not None:
                assert observed.file_bytes == result.bytes_written
            if receipt is not None:
                assert observed.file_count == receipt["file_count"]
                assert observed.file_bytes == receipt["file_bytes"]
                assert observed.snapshot_time == receipt["snapshot_time"]

        if publish_case in {
            "existing_full_admission",
            "existing_full_source_eof",
            "existing_full_prior_observation",
            "existing_full_held_prior",
        }:
            # This is an actual distinct subsequent manual queue attempt after
            # an actual first metadata COMMIT and actual immutable receipt.
            # No source I/O, native writer, new journal or publication occurs.
            assert result is not None and receipt is not None
            next_run = uuid4()
            async with db.in_tenant(tenant) as tx:
                next_job = await enqueue(
                    tx,
                    tenant_id=tenant,
                    kind="sync_run",
                    target_id=sync_id,
                    payload={"run_id": str(next_run)},
                    idempotency_key=f"synthetic-sync:{next_run}",
                )
                assert next_job is not None and next_job != job_id
                await tx.execute(
                    """INSERT INTO df.sync_runs(id,tenant_id,sync_id,trigger,status,
                                                mode,job_id,started_at)
                       VALUES($1,$2,$3,'manual','running','full',$4,clock_timestamp())""",
                    next_run,
                    tenant,
                    sync_id,
                    next_job,
                )
            claimed_next = await claim(db, ("sync_run",), 2, "synthetic-sync-existing")
            assert claimed_next is not None and claimed_next.id == next_job
            next_ctx = JobContext(db, claimed_next, SYSTEM_CLOCK)
            with pytest.raises(SyncAdmissionInvalid):
                # An existing target cannot use the initial-only entry.
                await prepare_initial_sync_read(next_ctx, settings)
            current = await prepare_existing_full_admission(next_ctx, settings)
            assert current.run_id == next_run and current.job_id == next_job
            assert current.history.attempt_id == started.id
            assert current.history.run_id == run_id and current.history.job_id == job_id
            assert current.history.target_id == started.target_dataset_id
            assert current.history.native_table_uuid == witness.target.table_uuid
            assert current.history.native_table_id == witness.target.table_id
            assert current.history.snapshot_id == observed.witness.snapshot_id
            assert current.history.row_count == observed.rows == 2
            assert current.history.file_count == observed.file_count
            assert current.history.file_bytes == observed.file_bytes
            assert current.definition.digest() == read.admission.definition.digest()
            assert current.owner.policy_version == receipt["policy_version"]
            assert current.history.historical_policy_version == receipt["policy_version"]
            assert current.owner.policy_version != read.admission.owner.policy_version
            await verify_existing_full_admission(next_ctx, settings, current)
            if publish_case == "existing_full_source_eof":
                live_dsn = cast(Callable[[str], str], request.getfixturevalue("live_dsn"))
                await exercise_existing_source_eof(
                    next_ctx,
                    settings,
                    worker,
                    tmp_path,
                    current,
                    witness,
                    live_dsn("pg16"),
                    config.database,
                    config.username,
                )
                return
            if publish_case == "existing_full_prior_observation":
                await exercise_existing_prior_observation(
                    next_ctx,
                    settings,
                    worker,
                    tmp_path,
                    current,
                    witness,
                    migrated_db.app_dsn,
                )
                return
            if publish_case == "existing_full_held_prior":
                await exercise_existing_held_prior(
                    next_ctx, settings, worker, tmp_path, current, witness, migrated_db.app_dsn
                )
                return
            # Real current policy revision is separate from the immutable
            # historical receipt. Re-verification rejects the stale admission.
            async with db.in_tenant(tenant) as tx:
                revised = await _bump(tx, tenant)
            with pytest.raises(SyncAdmissionInvalid, match="sync_source_changed"):
                await verify_existing_full_admission(next_ctx, settings, current)
            fresh = await prepare_existing_full_admission(next_ctx, settings)
            assert fresh.owner.policy_version == revised and fresh.history == current.history

            # Actual stale metadata pin cannot be treated as a native witness.
            # This is a throwaway synthetic row, restored before testing owner
            # and lease independently. No native data is modified.
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.datasets SET last_snapshot_id=$2 WHERE id=$1",
                    started.target_dataset_id,
                    current.history.snapshot_id + 1,
                )
            with pytest.raises(SyncAdmissionInvalid):
                await prepare_existing_full_admission(next_ctx, settings)
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.datasets SET last_snapshot_id=$2 WHERE id=$1",
                    started.target_dataset_id,
                    current.history.snapshot_id,
                )
            await prepare_existing_full_admission(next_ctx, settings)
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.datasets SET upstream_deleted=true WHERE id=$1", dataset
                )
            with pytest.raises(SyncAdmissionInvalid):
                await prepare_existing_full_admission(next_ctx, settings)
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.datasets SET upstream_deleted=false WHERE id=$1", dataset
                )
            await prepare_existing_full_admission(next_ctx, settings)
            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    "UPDATE df.org_members SET status='disabled' WHERE id=$1",
                    owner.user_id,
                )
            with pytest.raises(SyncAdmissionInvalid):
                await prepare_existing_full_admission(next_ctx, settings)
            async with db.in_tenant(tenant) as tx:
                # Only the isolated fixture restores its own synthetic owner.
                await tx.execute(
                    "UPDATE df.org_members SET status='active' WHERE id=$1",
                    owner.user_id,
                )
                await _bump(tx, tenant)
            await prepare_existing_full_admission(next_ctx, settings)
            # Deliberately observe real DB clock expiry *after* genuine
            # entry lease check and target metadata validation. The held SHARE
            # row lock does not freeze the database clock; local event remains
            # unset. The real final DB lease observation must reject.
            actual_target_shape = sync_existing_full_admission._target_shape
            late_checks = 0

            async def wait_for_actual_expiry(
                tx: Tx, own_tenant: UUID, own_sync: UUID, row: Row, definition: SyncDefinition
            ) -> tuple[tuple[UUID, datetime], ...]:
                nonlocal late_checks
                stamps = await actual_target_shape(tx, own_tenant, own_sync, row, definition)
                assert not next_ctx.lease_lost.is_set()
                assert (
                    await tx.fetchval(
                        "SELECT locked_until>=clock_timestamp() FROM df.df_jobs WHERE id=$1",
                        next_job,
                    )
                    is True
                )
                late_checks += 1
                async with asyncio.timeout(7):
                    while (
                        await tx.fetchval(
                            "SELECT locked_until>=clock_timestamp() FROM df.df_jobs WHERE id=$1",
                            next_job,
                        )
                        is True
                    ):
                        await asyncio.sleep(0.025)
                assert not next_ctx.lease_lost.is_set()
                return stamps

            async with db.in_tenant(tenant) as tx:
                await tx.execute(
                    """UPDATE df.df_jobs SET locked_until=clock_timestamp()+interval '5 seconds'
                       WHERE id=$1 AND status='running'""",
                    next_job,
                )
            with monkeypatch.context() as local_patch:
                local_patch.setattr(
                    sync_existing_full_admission, "_target_shape", wait_for_actual_expiry
                )
                with pytest.raises(LeaseLost):
                    await prepare_existing_full_admission(next_ctx, settings)
            assert late_checks == 1
            # A separate freshly observed invocation also refuses the now
            # actually expired job at entry, no second metadata or native work.
            with pytest.raises(LeaseLost):
                await prepare_existing_full_admission(next_ctx, settings)
            async with db.in_tenant(tenant) as tx:
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.sync_initial_attempts WHERE sync_id=$1", sync_id
                    )
                    == 1
                )
                assert (
                    await tx.fetchval(
                        "SELECT count(*) FROM df.sync_initial_publication_receipts "
                        "WHERE attempt_id=$1",
                        started.id,
                    )
                    == 1
                )
                assert (
                    await tx.fetchval(
                        """SELECT status='running' AND rows_read=0 AND rows_inserted=0
                              AND cardinality(snapshot_ids)=0 AND chunks_done=0
                       FROM df.sync_runs WHERE id=$1""",
                        next_run,
                    )
                    is True
                )
                assert (
                    await tx.fetchval(
                        "SELECT status='running' AND result IS NULL FROM df.df_jobs WHERE id=$1",
                        next_job,
                    )
                    is True
                )
                assert (
                    await tx.fetchval("SELECT last_run_id FROM df.syncs WHERE id=$1", sync_id)
                    == run_id
                )
            check2 = await prepare_local_lake(
                db, settings, tenant, intent="open", reserved_native_test=True
            )
            async with open_reserved_readonly_worker_lake(
                _spec(tmp_path, worker.extension_dir, tenant), check2
            ) as con2:
                actual_last = verify_initial_snapshot(
                    con2,
                    witness,
                    read.admission.definition,
                    sync_id=UUID(str(sync_id)),
                )
                assert actual_last == observed
                assert con2.execute(
                    "SELECT id,amount FROM lake.raw.raw_orders ORDER BY id"
                ).fetchall() == list(expected)

    async def bounded_fixture() -> None:
        db = await Database.open(migrated_db.app_secret, max_size=2, application_name="df-test")
        try:
            await body(db)
        finally:
            try:
                async with asyncio.timeout(4):
                    await db.close()
            except TimeoutError:
                db.terminate()
                pytest.fail("synthetic publication pool teardown timed out; cleanup unconfirmed")

    try:
        run(bounded_fixture())
    finally:
        if identities:
            run(_drop_roles(migrated_db, *identities))
