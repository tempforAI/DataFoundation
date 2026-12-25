"""Actual RLS aggregate metrics across independent synthetic tenants."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from uuid import uuid4

import pytest

from datafoundation.config import Role, load_settings
from datafoundation.operational_metrics import publish_metrics, snapshot
from datafoundation.store import Database
from tests.support.env import base_env
from tests.support.metadb import MetaDb, run
from tests.support.metadb_fixtures import with_db
from tests.support.tenants import new_tenant

pytestmark = pytest.mark.live


@pytest.mark.req("14:14-30")
def test_metrics_aggregate_real_audit_jobs_and_heartbeat(
    migrated_db: MetaDb, tmp_path: Path
) -> None:
    settings = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.TOOLS
    )

    async def body(db: Database) -> None:
        a, b = await new_tenant(db), await new_tenant(db)
        async with db.platform() as tx:
            for role in ("embedded", "worker"):
                await tx.execute(
                    """INSERT INTO df.df_worker_heartbeats
                       (worker_id,host,role,version,started_at,beat_at)
                       VALUES($1,'synthetic',$1,'test',clock_timestamp(),clock_timestamp())""",
                    role,
                )
        for index, tenant in enumerate((a, b)):
            async with db.in_tenant(tenant) as tx:
                for duration in range(1 + index * 10, 11 + index * 10):
                    await tx.execute(
                        """INSERT INTO df.access_log(tenant_id,request_id,query_id,channel,origin,
                         principal_kind,principal_id,status,duration_ms)
                         VALUES($1,$2,$3,'sql','console','member','synthetic','ok',$4)""",
                        tenant,
                        uuid4(),
                        uuid4(),
                        duration,
                    )
                await tx.execute(
                    """INSERT INTO df.access_log(tenant_id,request_id,channel,origin,
                     principal_kind,principal_id,status,duration_ms)
                     VALUES($1,$2,'sql','console','member','synthetic','ok',99999)""",
                    tenant,
                    uuid4(),
                )
                await tx.execute(
                    """INSERT INTO df.access_log(tenant_id,request_id,query_id,channel,origin,
                     principal_kind,principal_id,status,error_code,duration_ms)
                     VALUES($1,$2,$3,'sql','console','member','synthetic','rejected','engine_busy',99999)""",
                    tenant,
                    uuid4(),
                    uuid4(),
                )
                await tx.execute(
                    """INSERT INTO df.df_jobs(tenant_id,kind,idempotency_key,run_at)
                       VALUES($1,'source_discovery',$2,clock_timestamp()-interval '40 minutes')""",
                    tenant,
                    str(uuid4()),
                )
                await tx.execute(
                    """INSERT INTO df.df_jobs(tenant_id,kind,idempotency_key,status,finished_at)
                       VALUES($1,'source_discovery',$2,'failed',clock_timestamp())""",
                    tenant,
                    str(uuid4()),
                )
                await tx.execute(
                    """INSERT INTO df.audit_integrity_checks(tenant_id,status,detail)
                       VALUES($1,$2,'{"log_kind":"access"}'::jsonb)""",
                    tenant,
                    "mismatch" if index == 0 else "ok",
                )
                if index == 0:
                    await tx.execute(
                        """INSERT INTO df.audit_integrity_checks(tenant_id,status,detail)
                           VALUES($1,'ok','{"log_kind":"operation"}'::jsonb)""",
                        tenant,
                    )
                    await tx.execute(
                        """UPDATE df.tenants SET lake_enabled=true,lake_bytes_used=800,
                          lake_quota_bytes=1000 WHERE id=$1""",
                        tenant,
                    )
                    await tx.execute(
                        """UPDATE df.org_snapshots
                           SET synced_at=clock_timestamp()-interval '15 minutes',
                           last_error_code='fixture_failure' WHERE tenant_id=$1""",
                        tenant,
                    )
        result = await snapshot(db, settings, tmp_path)
        assert result["tenant_count"] == 2
        assert (result["active_workers"], result["active_embedded"]) == (1, 1)
        assert result["job_backlog"] == {"pending": 2, "running": 0}
        assert result["longest_due_job_seconds"] >= 2400
        assert result["failed_jobs_last_hour_by_kind"] == {"source_discovery": 2}
        assert result["org_stale_over_600s"] == 1 and result["org_max_age_seconds"] >= 900
        assert result["org_last_sync_failed_tenant_count"] == 1
        assert result["audit_latest_counts"] == {
            "ok": 0,
            "mismatch": 1,
            "verify_error": 0,
            "missing": 1,
        }
        assert (
            result["query_samples_complete"] is True and result["query_p95_ms_last_5m"]["sql"] == 19
        )
        assert (
            result["query_p95_ms_last_5m"]["web"] is None
            and result["query_audit_busy_last_5m"] == 2
        )
        assert result["maximum_lake_quota_ratio"] == 0.8
        assert result["db_connections"] >= 1 and result["db_max_connections"] >= 1
        assert result["disk_free_bytes"] >= 0 and result["pg_volume_free_bytes"] is None
        assert (
            result["upstream_consecutive_failures"] is None and result["process_rss_bytes"] is None
        )
        encoded = json.dumps(result)
        assert str(a) not in encoded and str(b) not in encoded and "fixture_failure" not in encoded

    run(with_db(migrated_db, body))


@pytest.mark.req("14:14-30")
def test_actual_metrics_log_uses_same_metadata_snapshot(
    migrated_db: MetaDb, tmp_path: Path
) -> None:
    settings = load_settings(
        base_env(db_url=migrated_db.app_dsn, admin_url=migrated_db.owner_dsn), Role.WORKER
    )

    async def body(db: Database) -> None:
        await new_tenant(db)
        stop = asyncio.Event()
        observed: list[logging.LogRecord] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                if record.getMessage() in {"metrics.snapshot", "metrics.snapshot_unavailable"}:
                    observed.append(record)
                    stop.set()

        logger = logging.getLogger("datafoundation.operational_metrics")
        handler = Capture()
        old_level = logger.level
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        try:
            async with asyncio.timeout(20):
                await publish_metrics(db, settings, tmp_path, stop)
        finally:
            logger.removeHandler(handler)
            logger.setLevel(old_level)
        assert len(observed) == 1 and observed[0].getMessage() == "metrics.snapshot"
        report = vars(observed[0])["metrics"]
        assert report["tenant_count"] == 1 and report["readyz_ok"] is None
        assert report["query_samples_complete"] is True
        assert report["query_p95_ms_last_5m"]["sql"] is None
        assert report["active_workers"] == 0

    run(with_db(migrated_db, body))
