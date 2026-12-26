"""Shared phase-one worker budget and truthful export-capability heartbeat."""

import os
import secrets
import socket
from pathlib import Path

from datafoundation.audit.export_jobs import register_audit_export
from datafoundation.config import Role, Settings
from datafoundation.engine.factory import EngineUnavailable
from datafoundation.engine.runtime import WorkerSnapshotSettings
from datafoundation.gateway.service import QueryService
from datafoundation.jobs.registry import Registry

from .jobs import register_embedded_export, register_export

# Existing verified stage-one kinds; file_ingest uses at most 512 MiB and now
# keeps its scheduler slot through native thread cancellation. Any future
# heavier kind needs a shared budget proof before export can be registered.
_PROVEN = frozenset(
    {
        "retention_cleanup",
        "audit_anchor",
        "audit_verify",
        "source_discovery",
        "source_health",
        "file_ingest",
        "action_execute",
        "action_expire",
        # Bounded metadata only, at most 500 columns; no native instance or raw rows.
        "ai_catalog",
    }
)


def register_shared_export_worker(
    registry: Registry,
    settings: Settings,
    extension_dir: Path,
    *,
    container_limit_mib: int | None,
) -> str:
    """Register only after the actual registry/worker/cgroup budget is proved.

    Return the normal host:pid:suffix worker ID with an export capability
    marker. The worker Runtime must use this returned ID for actual heartbeats.
    """
    if (
        settings.role is not Role.WORKER
        or settings.tier != 1
        or not set(registry.kinds()) <= _PROVEN
    ):
        raise EngineUnavailable("export worker configuration unsupported")
    worker = WorkerSnapshotSettings.from_settings(
        settings, extension_dir, container_limit_mib=container_limit_mib
    )
    concurrency = int(settings.worker_concurrency)
    worst_memory = max(512, worker.memory_mib)
    if not 1 <= concurrency <= 16 or concurrency * worst_memory > worker.budget_mib:
        raise EngineUnavailable("export worker memory budget exceeded")
    register_export(registry, worker)
    register_audit_export(registry, worker.data_dir)
    return f"{socket.gethostname()}:{os.getpid()}:export-audit-{secrets.token_hex(4)}"


def register_embedded_export_runtime(
    registry: Registry,
    settings: Settings,
    shared: QueryService,
) -> str:
    """Only actual tier-one embedded runtime with existing server engine budget."""
    if (
        settings.role is not Role.SERVER
        or settings.tier != 1
        or not settings.jobs_embedded
        or not isinstance(shared, QueryService)
        or shared.publisher is None
        or not set(registry.kinds()) <= _PROVEN
    ):
        raise EngineUnavailable("embedded export configuration unsupported")
    register_embedded_export(registry, shared)
    register_audit_export(registry, shared.registry.runtime.data_dir)
    return f"{socket.gethostname()}:{os.getpid()}:embedded-export-audit-{secrets.token_hex(4)}"
