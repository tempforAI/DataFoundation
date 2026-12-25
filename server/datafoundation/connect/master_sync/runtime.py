"""Worker-only master sync composition; no entrypoint enables it implicitly."""

from pathlib import Path

from datafoundation.ai.runtime import mark_catalog
from datafoundation.bridge.worker_target import worker_target
from datafoundation.config import Role, Settings
from datafoundation.connect.master_sync.coordinator import MasterSyncCoordinator
from datafoundation.connect.master_sync.file_reader import EXTRA_MEMORY_MIB, FileSourceReader
from datafoundation.connect.master_sync.target import managed_target_factory
from datafoundation.engine.factory import EngineUnavailable
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.gateway.assembly import container_memory_mib
from datafoundation.gateway.exports.runtime import _PROVEN, register_shared_export_worker
from datafoundation.jobs.registry import Registry
from datafoundation.store import Database, StoreError

CAPABILITY = "master-file-v1"


def register_shared_master_worker(
    registry: Registry, db: Database, settings: Settings, extension_dir: Path
) -> str:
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
    )
    worker_id = register_shared_export_worker(
        registry, settings, extension_dir, container_limit_mib=actual_limit
    )
    coordinator.register(registry)
    # mark_catalog operates on the last field; apply it before adding master.
    worker_id = mark_catalog(worker_id, registry)
    if (
        registry.get("master_sync") is None
        or registry.get("export_run") is None
        or registry.get("audit_export_run") is None
    ):
        raise EngineUnavailable("master worker registration incomplete")
    return f"{worker_id}:{CAPABILITY}"


async def master_available(db: Database, settings: Settings) -> bool:
    """Only a recent actual worker with the complete capability ID qualifies."""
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
                r"^[^:]+:[0-9]+:export-audit-(catalog-)?[0-9a-f]{8}:master-file-v1$",
            )
            return available is True
    except StoreError:
        return False
