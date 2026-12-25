"""Single active source discovery admission inside the source write transaction."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from datafoundation.jobs.queue import enqueue
from datafoundation.store import Tx

from .repository import SourceConflict


class DiscoveryInProgress(SourceConflict):
    def __init__(self, job_id: UUID | None) -> None:
        super().__init__("discovery_in_progress")
        self.job_id = job_id


@dataclass(frozen=True)
class DiscoveryTicket:
    job_id: UUID
    discovery_id: UUID


async def schedule_discovery(
    tx: Tx, tenant: UUID, source: UUID, version: int, user: UUID
) -> DiscoveryTicket:
    """Caller holds the authorized tenant/source write locks.

    A completed/missing queue record cannot leave an old running batch
    permanently blocking the next explicit discovery.
    """
    running = await tx.fetchrow(
        """SELECT d.id,d.job_id,j.status AS job_status
        FROM df.source_discoveries d LEFT JOIN df.df_jobs j
          ON j.tenant_id=d.tenant_id AND j.id=d.job_id
          AND j.kind='source_discovery' AND j.target_id=d.source_id
        WHERE d.tenant_id=$1 AND d.source_id=$2 AND d.status='running'
        FOR UPDATE OF d""",
        tenant,
        source,
    )
    if running is not None:
        if running["job_status"] in {"pending", "running"}:
            raise DiscoveryInProgress(running["job_id"])
        await tx.execute(
            """UPDATE df.source_discoveries SET status='failed',
            error_code='discovery_job_incomplete',error_message='',
            finished_at=clock_timestamp() WHERE tenant_id=$1 AND id=$2
            AND status='running'""",
            tenant,
            running["id"],
        )
    # If an older orphan queue record still owns the source dedupe slot,
    # do not schedule two jobs. Only a source-matching job ID can be returned.
    orphan = await tx.fetchval(
        """SELECT id FROM df.df_jobs WHERE tenant_id=$1 AND target_id=$2
        AND kind='source_discovery' AND status IN ('pending','running')
        ORDER BY created_at,id LIMIT 1""",
        tenant,
        source,
    )
    if orphan is not None:
        raise DiscoveryInProgress(orphan)
    seq = await tx.fetchval(
        """SELECT COALESCE(max(seq),0)::bigint+1 FROM df.source_discoveries
        WHERE tenant_id=$1 AND source_id=$2""",
        tenant,
        source,
    )
    if type(seq) is not int or not 1 <= seq <= 2_147_483_647:
        raise SourceConflict("source_state_invalid")
    discovery = await tx.fetchval(
        """INSERT INTO df.source_discoveries(tenant_id,source_id,seq,config_version)
        VALUES($1,$2,$3,$4) RETURNING id""",
        tenant,
        source,
        seq,
        version,
    )
    if not isinstance(discovery, UUID):
        raise SourceConflict("source_state_invalid")
    job = await enqueue(
        tx,
        tenant_id=tenant,
        kind="source_discovery",
        target_id=source,
        idempotency_key=f"source-discovery:{discovery}",
        dedupe_key=f"source-discovery:{source}",
        payload={"discovery_id": str(discovery), "config_version": version},
        requested_by=user,
        priority=10,
    )
    if job is None:
        # The outer tenant transaction rolls back the new batch and any
        # predecessor reconciliation. Never emit a ticket for an unqueued job.
        raise DiscoveryInProgress(None)
    await tx.execute(
        """UPDATE df.source_discoveries SET job_id=$3 WHERE tenant_id=$1 AND id=$2""",
        tenant,
        discovery,
        job,
    )
    await tx.execute(
        """UPDATE df.sources SET discovery_status='running',updated_at=clock_timestamp()
        WHERE tenant_id=$1 AND id=$2""",
        tenant,
        source,
    )
    return DiscoveryTicket(job, discovery)
