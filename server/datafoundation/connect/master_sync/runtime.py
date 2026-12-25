"""Worker-only master sync composition; no entrypoint enables it implicitly."""

from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from uuid import UUID

from datafoundation.ai.runtime import mark_catalog
from datafoundation.bridge.worker_target import worker_target
from datafoundation.config import Role, Settings
from datafoundation.connect.master_sync.admission import FileAdmissionReader
from datafoundation.connect.master_sync.coordinator import MasterSyncCoordinator
from datafoundation.connect.master_sync.cron import TICK_KIND, CronTicks
from datafoundation.connect.master_sync.file_reader import EXTRA_MEMORY_MIB, FileSourceReader
from datafoundation.connect.master_sync.mapping import MappingError
from datafoundation.connect.master_sync.target import managed_target_factory
from datafoundation.engine.factory import EngineUnavailable
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.gateway.assembly import container_memory_mib
from datafoundation.gateway.exports.runtime import _PROVEN, register_shared_export_worker
from datafoundation.jobs.registry import Registry
from datafoundation.store import Database, StoreError

CAPABILITY = "master-file-v1"
CRON_CAPABILITY = "master-cron-v1"
_FILE_MARKER = r"^[^:]+:[0-9]+:export-audit-(catalog-)?[0-9a-f]{8}:master-file-v1"
FILE_PATTERN = _FILE_MARKER + r"(:master-cron-v1)?$"
CRON_PATTERN = _FILE_MARKER + r":master-cron-v1$"
REPAIR_BATCH = 4


class CronRepair:
    """Bounded round-robin over existing slots, each in its own tenant transaction.

    No state machine is inferred from a missing slot. A restart begins a new
    sweep; the durable generation, occurrence and queue reconciliation are the
    scheduler's authority, not this in-memory cursor.
    """

    def __init__(self, db: Database, ticks: CronTicks) -> None:
        self.db, self.ticks = db, ticks
        self.tenant: UUID | None = None
        self.mapping: UUID | None = None
        self.after_tenant: UUID | None = None

    def _next_tenant(self) -> None:
        self.after_tenant, self.tenant, self.mapping = self.tenant, None, None

    async def batch(self) -> None:
        if self.tenant is None:
            async with self.db.platform() as tx:
                tenant = await tx.fetchval(
                    """SELECT id FROM df.list_tenants() WHERE status='active'
                       AND ($1::uuid IS NULL OR id>$1) ORDER BY id LIMIT 1""",
                    self.after_tenant,
                )
            if tenant is None:
                self.after_tenant = None
                return
            if not isinstance(tenant, UUID):
                raise MappingError("mapping_invalid")
            self.tenant = tenant
        tenant = self.tenant
        async with self.db.in_tenant(tenant) as tx:
            current = await tx.fetchval("SELECT status FROM df.tenants WHERE id=$1", tenant)
            if current != "active":
                self._next_tenant()
                return
            rows = await tx.fetch(
                """SELECT master_sync_id FROM df.master_sync_schedules
                   WHERE tenant_id=$1 AND ($2::uuid IS NULL OR master_sync_id>$2)
                   ORDER BY master_sync_id LIMIT $3""",
                tenant,
                self.mapping,
                REPAIR_BATCH,
            )
        for row in rows:
            mapping = row["master_sync_id"]
            if not isinstance(mapping, UUID):
                raise MappingError("mapping_invalid")
            try:
                async with self.db.in_tenant(tenant) as tx:
                    current = await tx.fetchval("SELECT status FROM df.tenants WHERE id=$1", tenant)
                    if current != "active":
                        self._next_tenant()
                        return
                    await self.ticks.repair(tx, tenant, mapping)
            except (StoreError, MappingError):
                # Conflict or transient failure retains its durable slot; visit
                # the remaining mappings and retry this one on the next sweep.
                pass
            self.mapping = mapping
        if len(rows) < REPAIR_BATCH:
            self._next_tenant()


@dataclass(frozen=True)
class MasterCronWorker:
    """Identity of the exact registered worker and its mandatory repair hook."""

    worker_id: str
    registry: Registry
    repair: CronRepair


def register_shared_master_worker(
    registry: Registry, db: Database, settings: Settings, extension_dir: Path
) -> str:
    worker_id, _ = _register_master_worker(registry, db, settings, extension_dir)
    return worker_id


def register_shared_cron_worker(
    registry: Registry, db: Database, settings: Settings, extension_dir: Path
) -> MasterCronWorker:
    """Explicit combined registration; the worker uses its identity and repair hook."""
    worker_id, coordinator = _register_master_worker(
        registry, db, settings, extension_dir, cron_enabled=True
    )
    registry.register(TICK_KIND, coordinator.cron_ticks.handle, timeout=timedelta(seconds=30))
    if TICK_KIND not in registry.claimable(embedded=False) or TICK_KIND in registry.claimable(
        embedded=True
    ):
        raise EngineUnavailable("cron worker registration incomplete")
    return MasterCronWorker(
        f"{worker_id}:{CRON_CAPABILITY}", registry, CronRepair(db, coordinator.cron_ticks)
    )


def _register_master_worker(
    registry: Registry,
    db: Database,
    settings: Settings,
    extension_dir: Path,
    *,
    cron_enabled: bool = False,
) -> tuple[str, MasterSyncCoordinator]:
    """Prove the complete combined worker before registering or advertising.

    The actual entrypoint must use the returned ID unchanged for Runtime.
    The existing third-field capability markers retain their exact grammar;
    master-file-v1 is a separate fourth field, added only after registration.
    """
    kinds = frozenset(registry.kinds())
    if (
        settings.role is not Role.WORKER
        or settings.tier != 1
        or "file_ingest" not in kinds
        or not kinds <= _PROVEN
    ):
        raise EngineUnavailable("master worker configuration unsupported")
    actual_limit = container_memory_mib()
    if actual_limit is None:
        raise EngineUnavailable("master worker requires actual container limit")
    worker = WorkerSnapshotSettings.from_settings(
        settings, extension_dir, container_limit_mib=actual_limit
    )
    if worker.budget_mib * 5 > actual_limit * 4:
        raise EngineUnavailable("master worker budget exceeds 80 percent of container")
    concurrency = int(settings.worker_concurrency)
    # Existing export/audit runtime verifies the same base kinds and file
    # ingestion maximum. Master owns the native slot and additional bounded
    # Python source/plan memory; reserve worst-case *all* concurrent jobs.
    worst = max(512, worker.memory_mib, worker.memory_mib + EXTRA_MEMORY_MIB)
    if not 1 <= concurrency <= 16 or concurrency * worst > worker.budget_mib:
        raise EngineUnavailable("master worker memory budget exceeded")
    source = FileSourceReader(db, worker)
    coordinator = MasterSyncCoordinator(
        db,
        None,
        source,
        managed_targets=managed_target_factory(lambda tenant: worker_target(db, settings, tenant)),
        admission=FileAdmissionReader(Path(settings.data_dir)) if cron_enabled else None,
        min_interval=int(settings.values["DF_SCHEDULE_MIN_INTERVAL_SECONDS"]),
    )
    worker_id = register_shared_export_worker(
        registry, settings, extension_dir, container_limit_mib=actual_limit
    )
    coordinator.register(registry, cron_enabled=cron_enabled)
    # mark_catalog operates on the last field; apply it before adding master.
    worker_id = mark_catalog(worker_id, registry)
    if (
        registry.get("master_sync") is None
        or registry.get("export_run") is None
        or registry.get("audit_export_run") is None
    ):
        raise EngineUnavailable("master worker registration incomplete")
    return f"{worker_id}:{CAPABILITY}", coordinator


async def master_available(db: Database, settings: Settings) -> bool:
    """Manual supports both the existing four-field and exact cron marker."""
    return await _available(db, settings, FILE_PATTERN)


async def master_cron_available(db: Database, settings: Settings) -> bool:
    """Cron requires an actual fresh worker with the exact fifth field."""
    return await _available(db, settings, CRON_PATTERN)


async def _available(db: Database, settings: Settings, pattern: str) -> bool:
    if settings.role is not Role.SERVER or settings.tier != 1:
        return False
    try:
        async with db.platform() as tx:
            available = await tx.fetchval(
                """SELECT EXISTS(SELECT 1 FROM df.df_worker_heartbeats
                   WHERE role='worker'
                     AND beat_at>clock_timestamp()-interval '90 seconds'
                     AND beat_at<=clock_timestamp()
                     AND worker_id ~ $1)""",
                pattern,
            )
            return available is True
    except StoreError:
        return False
