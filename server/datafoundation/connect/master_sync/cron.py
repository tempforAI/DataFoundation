"""Durable cron slot domain. Not registered or exposed until actual capability is proven.

The queue tick is not an actual master_sync run. The mapping row is the
serialization point for slot/run state; tick locks its own job lease first.
Mutation paths holding the mapping never wait for existing job locks.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from datafoundation.audit.oplog import SYSTEM, record
from datafoundation.connect.master_sync.mapping import MappingError
from datafoundation.jobs.errors import JobFailed, JobRetry, LeaseLost
from datafoundation.jobs.queue import cancel, enqueue
from datafoundation.jobs.registry import JobContext
from datafoundation.jobs.schedule import next_fire
from datafoundation.store import Row, Tx

TICK_KIND = "master_sync_schedule"
Admission = Callable[[Tx, UUID, Row, datetime], Awaitable[None]]


def _doc(raw: object) -> Mapping[str, object]:
    value = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(value, dict):
        raise MappingError("schedule_cron_invalid")
    return value


def _next(doc: Mapping[str, object], now: datetime) -> datetime:
    if set(doc) != {"type", "cron", "timezone"} or doc["type"] != "cron":
        raise MappingError("schedule_cron_invalid")
    cron, timezone = doc["cron"], doc["timezone"]
    if not isinstance(cron, str) or not isinstance(timezone, str):
        raise MappingError("schedule_cron_invalid")
    return next_fire(cron, ZoneInfo(timezone), now)


async def _slot(tx: Tx, mapping: UUID) -> Row | None:
    # Caller already holds this tenant's mapping row lock.
    return await tx.fetchrow(
        "SELECT * FROM df.master_sync_schedules WHERE master_sync_id=$1 FOR UPDATE", mapping
    )


async def _mapping(tx: Tx, tenant: UUID, mapping: UUID, *, skip_locked: bool = False) -> Row | None:
    if skip_locked:
        return await tx.fetchrow(
            "SELECT * FROM df.master_syncs WHERE tenant_id=$1 AND id=$2 FOR UPDATE SKIP LOCKED",
            tenant,
            mapping,
        )
    return await tx.fetchrow(
        "SELECT * FROM df.master_syncs WHERE tenant_id=$1 AND id=$2 FOR UPDATE",
        tenant,
        mapping,
    )


async def _db_now(tx: Tx) -> datetime:
    now = await tx.fetchval("SELECT clock_timestamp()")
    if not isinstance(now, datetime):
        raise MappingError("schedule_cron_invalid")
    return now


async def _cancel_tick(tx: Tx, tenant: UUID, mapping: UUID, job: UUID) -> None:
    # A tick/followup may have its job locked while waiting for mapping.
    # SKIP LOCKED is an explicit conflict, not permission to ignore an active job.
    row = await tx.fetchrow(
        """SELECT status FROM df.df_jobs WHERE tenant_id=$1 AND id=$2
          AND target_id=$3 AND kind='master_sync_schedule' FOR UPDATE SKIP LOCKED""",
        tenant,
        job,
        mapping,
    )
    if row is None:
        exists = await tx.fetchval(
            "SELECT EXISTS(SELECT 1 FROM df.df_jobs WHERE id=$1 AND tenant_id=$2)", job, tenant
        )
        if exists:
            raise MappingError("master_sync_running")
        return
    if row["status"] == "pending" and not await cancel(tx, job):
        raise MappingError("master_sync_running")
    # A claimed tick has no external side effects. Its generation invalidation
    # makes it a no-op; never cancel a real running write from this helper.


async def _enqueue_tick(
    tx: Tx,
    tenant: UUID,
    mapping: UUID,
    generation: UUID,
    occurrence: UUID,
    when: datetime,
) -> UUID:
    # Repair/reschedule may re-create a canceled tick for the same logical
    # occurrence. Distinct job nonce avoids the all-history idempotency conflict.
    job = await enqueue(
        tx,
        tenant_id=tenant,
        kind=TICK_KIND,
        target_id=mapping,
        idempotency_key=f"master_schedule:{tenant}:{mapping}:{uuid4()}",
        dedupe_key=f"master_schedule:{tenant}:{mapping}",
        run_at=when,
        payload={"generation": str(generation), "occurrence": str(occurrence)},
    )
    if job is None:
        raise MappingError("master_sync_running")
    return job


async def replace_slot(
    tx: Tx,
    tenant: UUID,
    mapping: UUID,
    schedule: Mapping[str, object],
    *,
    enabled: bool,
    preserve: bool = False,
) -> None:
    """Create or retire a generation inside caller's authorized mapping save transaction.

    Requires the existing mapping locked or freshly inserted in this transaction.
    Explicit disable/legacy state reset clears due and future slot.
    """
    old = await _slot(tx, mapping)
    active = enabled and schedule.get("type") == "cron"
    if active and preserve and old is not None:
        return
    if old is not None:
        await _cancel_tick(tx, tenant, mapping, old["tick_job_id"])
        await tx.execute(
            "DELETE FROM df.master_sync_schedules WHERE tenant_id=$1 AND master_sync_id=$2",
            tenant,
            mapping,
        )
    if not active:
        return
    now = await _db_now(tx)
    generation, occurrence = uuid4(), uuid4()
    when = _next(schedule, now)
    job = await _enqueue_tick(tx, tenant, mapping, generation, occurrence, when)
    await tx.execute(
        """INSERT INTO df.master_sync_schedules
          (tenant_id,master_sync_id,generation,tick_job_id,tick_occurrence,next_fire_at)
          VALUES($1,$2,$3,$4,$5,$6)""",
        tenant,
        mapping,
        generation,
        job,
        occurrence,
        when,
    )


async def disable_locked(tx: Tx, tenant: UUID, mapping: UUID, row: Row) -> None:
    """Caller holds correct mapping lock, has checked current actor and CAS."""
    doc = _doc(row["schedule"])
    if doc.get("type") != "cron":
        raise MappingError("schedule_cron_invalid")
    await cancel_unclaimed_run(tx, tenant, mapping)
    await replace_slot(tx, tenant, mapping, doc, enabled=False)
    await tx.execute(
        "UPDATE df.master_syncs SET enabled=false,updated_at=clock_timestamp() WHERE id=$1",
        mapping,
    )


async def active_run(tx: Tx, mapping: UUID) -> bool:
    """Actual queued/running run or nonterminal job, not a future schedule tick."""
    return bool(
        await tx.fetchval(
            """SELECT EXISTS(SELECT 1 FROM df.master_sync_runs r
          LEFT JOIN df.df_jobs j ON j.tenant_id=r.tenant_id AND j.id=r.job_id
          WHERE r.master_sync_id=$1 AND (r.status IN ('queued','running')
              OR j.status IN ('pending','running')))""",
            mapping,
        )
    )


async def cancel_unclaimed_run(tx: Tx, tenant: UUID, mapping: UUID) -> None:
    """Disable/delete an actual pending job and run atomically; running writes block."""
    rows = await tx.fetch(
        """SELECT r.id,r.job_id,r.status AS run_status,j.status AS job_status,j.attempts
          FROM df.master_sync_runs r
          LEFT JOIN df.df_jobs j ON j.tenant_id=r.tenant_id AND j.id=r.job_id
          WHERE r.master_sync_id=$1 AND (r.status IN ('queued','running')
              OR j.status IN ('pending','running'))""",
        mapping,
    )
    if len(rows) > 1:
        raise MappingError("master_sync_running")
    if not rows:
        return
    row = rows[0]
    if row["job_status"] != "pending" or row["attempts"] != 0 or row["run_status"] != "queued":
        raise MappingError("master_sync_running")
    pending = await tx.fetchrow(
        """SELECT status,attempts FROM df.df_jobs WHERE tenant_id=$1 AND id=$2
          AND target_id=$3 AND kind='master_sync' AND payload->>'run_id'=$4
          FOR UPDATE SKIP LOCKED""",
        tenant,
        row["job_id"],
        mapping,
        str(row["id"]),
    )
    if pending is None or pending["status"] != "pending" or pending["attempts"] != 0:
        raise MappingError("master_sync_running")
    locked = await tx.fetchval(
        """SELECT id FROM df.master_sync_runs WHERE tenant_id=$1 AND id=$2 AND job_id=$3
          AND status='queued' FOR UPDATE SKIP LOCKED""",
        tenant,
        row["id"],
        row["job_id"],
    )
    if locked != row["id"]:
        raise MappingError("master_sync_running")
    if not await cancel(tx, row["job_id"]):
        raise MappingError("master_sync_running")
    # Own the exact job lock first; run-state row may be held by worker/recovery.
    # A valid pending queue row has no live owner.
    updated = await tx.fetchval(
        """UPDATE df.master_sync_runs SET status='canceled',error_code='job_terminated',
          finished_at=clock_timestamp() WHERE tenant_id=$1 AND id=$2 AND job_id=$3
          AND status='queued' RETURNING id""",
        tenant,
        row["id"],
        row["job_id"],
    )
    if updated != row["id"]:
        raise MappingError("master_sync_running")


async def _reconcile_terminal(tx: Tx, tenant: UUID, mapping: UUID) -> None:
    # Direct cancellation and old-worker failure may have no callback. Never
    # fabricate success from a done job, or overwrite a terminal run.
    rows = await tx.fetch(
        """SELECT r.id,r.job_id,j.status FROM df.master_sync_runs r
          JOIN df.df_jobs j ON j.tenant_id=r.tenant_id AND j.id=r.job_id
          WHERE r.tenant_id=$1 AND r.master_sync_id=$2 AND r.status IN ('queued','running')
            AND j.kind='master_sync' AND j.target_id=$2 AND j.payload->>'run_id'=r.id::text
            AND j.status IN ('failed','canceled')""",
        tenant,
        mapping,
    )
    for row in rows:
        status = await tx.fetchval(
            """SELECT status FROM df.df_jobs WHERE tenant_id=$1 AND id=$2
              AND kind='master_sync' AND target_id=$3 AND payload->>'run_id'=$4
              AND status IN ('failed','canceled') FOR UPDATE SKIP LOCKED""",
            tenant,
            row["job_id"],
            mapping,
            str(row["id"]),
        )
        if status not in {"failed", "canceled"}:
            continue
        locked = await tx.fetchval(
            """SELECT id FROM df.master_sync_runs WHERE tenant_id=$1 AND id=$2 AND job_id=$3
              AND status IN ('queued','running') FOR UPDATE SKIP LOCKED""",
            tenant,
            row["id"],
            row["job_id"],
        )
        if locked != row["id"]:
            continue
        await tx.execute(
            """UPDATE df.master_sync_runs SET status=$3,error_code='job_terminated',
              finished_at=clock_timestamp() WHERE tenant_id=$1 AND id=$2
              AND status IN ('queued','running')""",
            tenant,
            row["id"],
            status,
        )


async def _materialize(tx: Tx, tenant: UUID, mapping: UUID, occurrence: UUID) -> None:
    job = await enqueue(
        tx,
        tenant_id=tenant,
        kind="master_sync",
        target_id=mapping,
        idempotency_key=f"master_sync:{mapping}:{occurrence}",
        dedupe_key=f"master_sync:{mapping}",
        payload={"run_id": str(occurrence)},
    )
    if job is None:
        raise MappingError("master_sync_running")
    await tx.execute(
        """INSERT INTO df.master_sync_runs
          (id,tenant_id,master_sync_id,trigger,full_reconcile,status,job_id)
          VALUES($1,$2,$3,'schedule',false,'queued',$4)""",
        occurrence,
        tenant,
        mapping,
        job,
    )
    await record(
        tx,
        tenant_id=tenant,
        action="master_sync.run",
        actor=SYSTEM,
        target_type="master_sync",
        target_id=str(mapping),
        detail={"run_id": str(occurrence), "trigger": "schedule", "full": False},
    )


async def _block(tx: Tx, tenant: UUID, mapping: UUID, code: str) -> None:
    await tx.execute(
        "DELETE FROM df.master_sync_schedules WHERE tenant_id=$1 AND master_sync_id=$2",
        tenant,
        mapping,
    )
    await tx.execute(
        """UPDATE df.master_syncs SET state='invalid',invalid_reason=$3::jsonb,
          updated_at=clock_timestamp() WHERE tenant_id=$1 AND id=$2""",
        tenant,
        mapping,
        json.dumps({"code": code}),
    )
    await record(
        tx,
        tenant_id=tenant,
        action="master_sync.schedule_blocked",
        actor=SYSTEM,
        target_type="master_sync",
        target_id=str(mapping),
        detail={"code": code},
    )


class CronTicks:
    def __init__(self, admit: Admission) -> None:
        self.admit = admit

    async def handle(self, ctx: JobContext) -> Mapping[str, object]:
        mapping = ctx.job.target_id
        payload = ctx.job.payload
        if (
            mapping is None
            or ctx.job.kind != TICK_KIND
            or set(payload) != {"generation", "occurrence"}
        ):
            raise JobFailed("mapping_invalid")
        try:
            generation = UUID(str(payload["generation"]))
            occurrence = UUID(str(payload["occurrence"]))
        except (ValueError, TypeError) as exc:
            raise JobFailed("mapping_invalid") from exc
        tenant = ctx.job.tenant_id
        ctx.ensure_lease()
        async with ctx.tenant() as tx:
            # Existing queue lease is authoritative and locked in this short,
            # metadata-only transaction. Never use payload to authorize a run.
            live = await tx.fetchval(
                """SELECT id FROM df.df_jobs WHERE tenant_id=$1 AND id=$2
                  AND target_id=$3 AND kind='master_sync_schedule' AND status='running'
                  AND locked_by=$4 AND attempts=$5 AND locked_until>=clock_timestamp()
                  FOR UPDATE""",
                tenant,
                ctx.job.id,
                mapping,
                ctx.job.locked_by,
                ctx.job.attempts,
            )
            if live != ctx.job.id:
                raise LeaseLost(str(ctx.job.id))
            row = await _mapping(tx, tenant, mapping)
            if row is None:
                return {"stale": True}
            slot = await _slot(tx, mapping)
            if (
                slot is None
                or slot["generation"] != generation
                or slot["tick_job_id"] != ctx.job.id
                or slot["tick_occurrence"] != occurrence
            ):
                return {"stale": True}
            if not row["enabled"] or row["state"] != "ok":
                await tx.execute(
                    "DELETE FROM df.master_sync_schedules WHERE master_sync_id=$1", mapping
                )
                return {"stale": True}
            doc = _doc(row["schedule"])
            if doc.get("type") != "cron":
                await tx.execute(
                    "DELETE FROM df.master_sync_schedules WHERE master_sync_id=$1", mapping
                )
                return {"stale": True}
            now = await _db_now(tx)
            if slot["next_fire_at"] > now:
                # Queue/slot clocks disagree: do not execute a future occurrence.
                raise JobRetry("schedule_not_due")
            try:
                await self.admit(tx, tenant, row, now)
            except MappingError:
                # No automatic replay after an authorization/identity failure.
                await _block(tx, tenant, mapping, "mapping_invalid")
                return {"blocked": True}
            due = slot["due_occurrence"] or occurrence
            due_at = slot["due_at"] or slot["next_fire_at"]
            busy = await active_run(tx, mapping)
            if not busy:
                await _materialize(tx, tenant, mapping, due)
            future = _next(doc, max(now, slot["next_fire_at"]))
            next_occurrence = uuid4()
            next_job = await _enqueue_tick(tx, tenant, mapping, generation, next_occurrence, future)
            await tx.execute(
                """UPDATE df.master_sync_schedules SET tick_job_id=$3,tick_occurrence=$4,
                  next_fire_at=$5,last_processed=$6,due_occurrence=$7,due_at=$8
                  WHERE tenant_id=$1 AND master_sync_id=$2""",
                tenant,
                mapping,
                next_job,
                next_occurrence,
                future,
                occurrence,
                due if busy else None,
                due_at if busy else None,
            )
            # No authorization/lease result outlives a real expired lease.
            if not await tx.fetchval(
                """SELECT EXISTS(SELECT 1 FROM df.df_jobs WHERE id=$1 AND tenant_id=$2
                  AND status='running' AND locked_by=$3 AND attempts=$4
                  AND locked_until>=clock_timestamp())""",
                ctx.job.id,
                tenant,
                ctx.job.locked_by,
                ctx.job.attempts,
            ):
                raise LeaseLost(str(ctx.job.id))
            return {"deferred": busy}

    async def consume_due(self, tx: Tx, tenant: UUID, mapping: UUID) -> None:
        """Called by real actual-run terminal followup, after queue.finish."""
        # queue.finish already owns its job row. Do not wait on a concurrent
        # mapping mutation; durable due state is then left to tick/hourly repair.
        row = await _mapping(tx, tenant, mapping, skip_locked=True)
        if row is None:
            return
        slot = await _slot(tx, mapping)
        if slot is None or slot["due_occurrence"] is None:
            return
        if (
            not row["enabled"]
            or row["state"] != "ok"
            or _doc(row["schedule"]).get("type") != "cron"
        ):
            # Existing future tick is inert but may remain pending until its time;
            # a later explicit disable/save retires it. Runtime repair must retire it.
            return
        if await active_run(tx, mapping):
            return
        now = await _db_now(tx)
        # An overdue authoritative next tick coalesces itself with this due
        # intent. Do not create two catch-up runs on one restart boundary.
        if slot["next_fire_at"] <= now:
            return
        try:
            await self.admit(tx, tenant, row, now)
        except MappingError:
            # Never remove pointer while a pending tick is unretired. Disable
            # state; the worker/repair retires it without any source I/O.
            await tx.execute(
                "UPDATE df.master_syncs SET state='invalid' WHERE tenant_id=$1 AND id=$2",
                tenant,
                mapping,
            )
            return
        await _materialize(tx, tenant, mapping, slot["due_occurrence"])
        await tx.execute(
            """UPDATE df.master_sync_schedules SET due_occurrence=NULL,due_at=NULL
              WHERE tenant_id=$1 AND master_sync_id=$2""",
            tenant,
            mapping,
        )

    async def repair(self, tx: Tx, tenant: UUID, mapping: UUID) -> bool:
        """One bounded repair; caller enumerates active tenants/mappings hourly.

        No legacy slot is synthesized. Pointer repair retains logical occurrence
        with a new job nonce; existing pending/running jobs use normal recovery.
        """
        row = await _mapping(tx, tenant, mapping)
        if row is None:
            return False
        slot = await _slot(tx, mapping)
        if slot is None:
            return False
        doc = _doc(row["schedule"])
        if not row["enabled"] or row["state"] != "ok" or doc.get("type") != "cron":
            await replace_slot(tx, tenant, mapping, doc, enabled=False)
            return False
        now = await _db_now(tx)
        try:
            await self.admit(tx, tenant, row, now)
        except MappingError:
            await replace_slot(tx, tenant, mapping, doc, enabled=False)
            await _block(tx, tenant, mapping, "mapping_invalid")
            return False
        await _reconcile_terminal(tx, tenant, mapping)
        if (
            slot["due_occurrence"] is not None
            and slot["next_fire_at"] > now
            and not await active_run(tx, mapping)
        ):
            await _materialize(tx, tenant, mapping, slot["due_occurrence"])
            await tx.execute(
                """UPDATE df.master_sync_schedules SET due_occurrence=NULL,due_at=NULL
                  WHERE tenant_id=$1 AND master_sync_id=$2""",
                tenant,
                mapping,
            )
        job = await tx.fetchrow(
            """SELECT status FROM df.df_jobs WHERE tenant_id=$1 AND id=$2
              AND kind='master_sync_schedule' AND target_id=$3 FOR UPDATE SKIP LOCKED""",
            tenant,
            slot["tick_job_id"],
            mapping,
        )
        if job is None and await tx.fetchval(
            "SELECT EXISTS(SELECT 1 FROM df.df_jobs WHERE tenant_id=$1 AND id=$2)",
            tenant,
            slot["tick_job_id"],
        ):
            return False
        if job is not None and job["status"] in {"pending", "running"}:
            return False
        new = await _enqueue_tick(
            tx,
            tenant,
            mapping,
            slot["generation"],
            slot["tick_occurrence"],
            slot["next_fire_at"],
        )
        await tx.execute(
            """UPDATE df.master_sync_schedules SET tick_job_id=$3
              WHERE tenant_id=$1 AND master_sync_id=$2""",
            tenant,
            mapping,
            new,
        )
        return True
