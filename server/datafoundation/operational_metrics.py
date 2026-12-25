"""Local operational counters (14 §8.3), with honest unknowns.

Read platform state and each tenant through the ordinary RLS transactions. No
customer rows, SQL text, identifiers, URLs, or credentials enter the snapshot.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import datafoundation
from datafoundation.config import Role, Settings
from datafoundation.engine.resources import measured_memory_limit_bytes
from datafoundation.startup import Readiness
from datafoundation.store import Database, StoreError, Tx

log = logging.getLogger(__name__)
_CHANNELS = ("web", "sql", "agent", "dashboard", "open_api", "job")
_HISTOGRAM_CAP = 20_000


def _process_memory() -> tuple[int | None, int | None]:
    rss = None
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) == 3 and parts[1].isdigit() and parts[2] == "kB":
                    rss = int(parts[1]) * 1024
                break
    except OSError:
        pass
    return rss, measured_memory_limit_bytes()


def _nearest_rank(hist: Counter[int]) -> int | None:
    if not hist:
        return None
    target = (hist.total() * 95 + 99) // 100
    seen = 0
    for value, count in sorted(hist.items()):
        seen += count
        if seen >= target:
            return value
    raise AssertionError("invalid histogram")


async def _tenant_summary(tx: Tx, at: datetime) -> dict[str, Any]:
    jobs = await tx.fetchrow(
        """SELECT count(*) FILTER (WHERE status='pending')::bigint AS pending,
                  count(*) FILTER (WHERE status='running')::bigint AS running,
                  extract(epoch FROM $1::timestamptz-min(run_at) FILTER
                    (WHERE status='pending' AND run_at<=$1::timestamptz)) AS longest_due
           FROM df.df_jobs""",
        at,
    )
    failed = await tx.fetch(
        """SELECT kind,count(*) AS n FROM df.df_jobs WHERE status='failed'
           AND finished_at>$1::timestamptz-interval '1 hour'
           AND finished_at<=$1::timestamptz GROUP BY kind""",
        at,
    )
    organisation = await tx.fetchrow(
        """SELECT extract(epoch FROM $1::timestamptz-synced_at) AS age,
                  last_error_code<>'' AS last_failed FROM df.org_snapshots""",
        at,
    )
    audit = await tx.fetch(
        """SELECT DISTINCT ON (detail->>'log_kind') detail->>'log_kind' AS kind,status
           FROM df.audit_integrity_checks WHERE detail->>'log_kind' IN ('operation','access')
           ORDER BY detail->>'log_kind',checked_at DESC,id DESC"""
    )
    lake = await tx.fetchval(
        """SELECT CASE WHEN lake_enabled AND lake_quota_bytes IS NOT NULL
                    THEN lake_bytes_used::numeric/lake_quota_bytes ELSE NULL END FROM df.tenants"""
    )
    busy = await tx.fetchval(
        """SELECT count(*) FROM df.access_log
           WHERE occurred_at>$1::timestamptz-interval '5 minutes' AND occurred_at<=$1::timestamptz
           AND query_id IS NOT NULL
           AND error_code IN ('engine_busy','too_many_requests','source_busy')""",
        at,
    )
    return {
        "jobs": jobs,
        "failed": failed,
        "organisation": organisation,
        "audit": audit,
        "lake": lake,
        "busy": int(busy),
    }


async def snapshot(db: Database, settings: Settings, data_root: Path) -> dict[str, Any]:
    async with db.platform() as tx:
        tenants = await tx.fetch("SELECT id FROM df.list_tenants()")
        state = await tx.fetchval("SELECT state FROM df.zens_link WHERE id=1")
        at = await tx.fetchval("SELECT statement_timestamp()")
        workers = await tx.fetchrow(
            """SELECT count(*) FILTER (WHERE role='worker' AND
                     beat_at>$1::timestamptz-interval '90 seconds') AS workers,
                     count(*) FILTER (WHERE role='embedded' AND
                     beat_at>$1::timestamptz-interval '90 seconds') AS embedded,
                     extract(epoch FROM $1::timestamptz-max(beat_at) FILTER
                     (WHERE role='worker')) AS worker_age
               FROM df.df_worker_heartbeats""",
            at,
        )
        connections = await tx.fetchrow(
            """SELECT coalesce(sum(numbackends),0)::bigint AS connections,
               current_setting('max_connections')::integer AS max_connections
               FROM pg_stat_database"""
        )
    if workers is None or connections is None or not isinstance(at, datetime):
        raise StoreError("metrics_metadata_unavailable")
    backlog = {"pending": 0, "running": 0}
    longest_due: float | None = None
    failed: Counter[str] = Counter()
    org_max: float | None = None
    org_missing = org_stale = org_failed = busy = 0
    lake_max: float | None = None
    audit_counts = {"ok": 0, "mismatch": 0, "verify_error": 0, "missing": 0}
    hist: dict[str, Counter[int]] = {channel: Counter() for channel in _CHANNELS}
    complete = True
    for tenant in tenants:
        async with asyncio.timeout(2), db.in_tenant(tenant["id"]) as tx:
            data = await _tenant_summary(tx, at)
            org = data["organisation"]
            if org is None:
                org_missing += 1
            else:
                age = max(0.0, float(org["age"]))
                org_max = max(org_max or 0, age)
                org_stale += int(age > 600)
                org_failed += int(org["last_failed"])
            jobs = data["jobs"]
            if jobs is None:
                raise StoreError("metrics_metadata_unavailable")
            for key in backlog:
                backlog[key] += int(jobs[key])
            if jobs["longest_due"] is not None:
                longest_due = max(longest_due or 0, float(jobs["longest_due"]))
            for failure in data["failed"]:
                failed[failure["kind"]] += int(failure["n"])
            audit = {row["kind"]: row["status"] for row in data["audit"]}
            status = (
                "mismatch"
                if "mismatch" in audit.values()
                else "verify_error"
                if "error" in audit.values()
                else "ok"
                if audit == {"operation": "ok", "access": "ok"}
                else "missing"
            )
            audit_counts[status] += 1
            if data["lake"] is not None:
                lake_max = max(lake_max or 0, float(data["lake"]))
            busy += data["busy"]
            if complete:
                # Only successful real gateway queries, not duplicated tool audit.
                # Histogram preserves exact nearest-rank p95 across tenants, without
                # loading SQL, individual query IDs, raw row data or unlimited bins.
                bins = await tx.fetch(
                    """SELECT channel,duration_ms,count(*) AS n FROM df.access_log
                       WHERE occurred_at>$1::timestamptz-interval '5 minutes'
                         AND occurred_at<=$1::timestamptz
                         AND query_id IS NOT NULL AND status='ok' AND purpose='query'
                       GROUP BY channel,duration_ms LIMIT $2""",
                    at,
                    _HISTOGRAM_CAP + 1,
                )
                if len(bins) > _HISTOGRAM_CAP:
                    complete = False
                else:
                    for row in bins:
                        hist[row["channel"]][int(row["duration_ms"])] += int(row["n"])
                    if sum(map(len, hist.values())) > _HISTOGRAM_CAP:
                        complete = False
                if not complete:
                    hist = {channel: Counter() for channel in _CHANNELS}
    try:
        disk = shutil.disk_usage(data_root)
    except OSError:
        disk = None
    rss, limit = _process_memory()
    local = settings.role in (Role.SERVER, Role.WORKER)
    return {
        "version": datafoundation.__version__,
        "tier": settings.tier,
        "mode": settings.deploy_mode,
        "paired": state == "paired",
        "pairing_state": state or "unpaired",
        "tenant_count": len(tenants),
        "active_workers": int(workers["workers"]),
        "active_embedded": int(workers["embedded"]),
        "latest_worker_heartbeat_age_seconds": (
            max(0.0, float(workers["worker_age"])) if workers["worker_age"] is not None else None
        ),
        "job_backlog": backlog,
        "longest_due_job_seconds": longest_due,
        "failed_jobs_last_hour_by_kind": dict(failed),
        "org_missing": org_missing,
        "org_stale_over_600s": org_stale,
        "org_max_age_seconds": org_max,
        "org_last_sync_failed_tenant_count": org_failed,
        "org_configured_stale_threshold_seconds": int(settings.org_max_stale_seconds)
        if settings.role is Role.SERVER
        else None,
        "audit_latest_counts": audit_counts,
        "maximum_lake_quota_ratio": lake_max,
        "disk_free_bytes": disk.free if disk else None,
        "disk_total_bytes": disk.total if disk else None,
        "pg_volume_free_bytes": None,
        "db_connections": int(connections["connections"]),
        "db_max_connections": int(connections["max_connections"]),
        "process_rss_bytes": rss if local else None,
        "cgroup_memory_limit_bytes": limit if local else None,
        "query_p95_ms_last_5m": {key: _nearest_rank(values) for key, values in hist.items()}
        if complete
        else None,
        "query_samples_complete": complete,
        "query_audit_busy_last_5m": busy,
        # These are external or process-local observations not proved by an
        # isolated catalog/metadata read. Never substitute a default healthy zero.
        "upstream_consecutive_failures": None,
        "container_restarts_last_24h": None,
        "last_successful_backup_age_seconds": None,
        "readyz_failure_observed_seconds": None,
    }


async def publish_metrics(
    db: Database,
    settings: Settings,
    data_root: Path,
    stop: asyncio.Event,
    readiness: Readiness | None = None,
) -> None:
    first_failed: float | None = None
    while not stop.is_set():
        started = time.monotonic()
        ready: bool | None = None
        if readiness is not None:
            try:
                async with asyncio.timeout(2):
                    checks = await readiness.checks()
                ready = bool(checks) and all(value == "ok" for value in checks.values())
            except (StoreError, TimeoutError, OSError):
                ready = False
            if ready:
                first_failed = None
            elif first_failed is None:
                first_failed = time.monotonic()
        try:
            async with asyncio.timeout(15):
                report = await snapshot(db, settings, data_root)
            report["readyz_ok"] = ready
            report["readyz_failure_observed_seconds"] = (
                None
                if ready is None
                else 0.0
                if ready
                else max(0.0, time.monotonic() - first_failed)
                if first_failed is not None
                else None
            )
            log.info("metrics.snapshot", extra={"metrics": report})
        except (StoreError, TimeoutError, OSError):
            log.warning("metrics.snapshot_unavailable", extra={"readyz_ok": ready})
        try:
            await asyncio.wait_for(stop.wait(), max(0.0, 60 - (time.monotonic() - started)))
        except TimeoutError:
            continue
