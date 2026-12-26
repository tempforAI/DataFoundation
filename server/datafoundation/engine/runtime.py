"""Configuration boundary for the phase-one snapshot engine.

The future gateway supplies authorized rewritten SQL and registry generation;
the worker scheduler supplies task identity. No arbitrary attachment path,
tenant file path, or raw environment reading is accepted here.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from datafoundation.config import Role, Settings

from .async_query import AsyncSnapshotEngine
from .cache import CacheLimits, InstanceCache
from .factory import EngineUnavailable, SnapshotSpec
from .federated import FederatedRuntime


def _budget(settings: Settings, container_limit_mib: int | None) -> int:
    configured = settings.engine_memory_budget
    if container_limit_mib is not None and (
        type(container_limit_mib) is not int or container_limit_mib <= 0
    ):
        raise EngineUnavailable("invalid container memory limit")
    if configured is None:
        if container_limit_mib is None:
            raise EngineUnavailable("engine memory budget requires a container limit")
        configured = container_limit_mib * 60 // 100
    if (
        type(configured) is not int
        or configured < 1
        or (container_limit_mib is not None and configured > container_limit_mib * 80 // 100)
    ):
        raise EngineUnavailable("invalid engine memory budget")
    return configured


@dataclass(frozen=True)
class ServerSnapshotRuntime:
    data_dir: Path
    extension_dir: Path
    cache: InstanceCache
    engine: AsyncSnapshotEngine
    api_projection_reserved_mib: int = 0
    federated: FederatedRuntime | None = None

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        extension_dir: Path,
        *,
        container_limit_mib: int | None = None,
        reserve_api_projection: bool = False,
        reserve_federated: bool = False,
    ) -> ServerSnapshotRuntime:
        if settings.role is not Role.SERVER:
            raise EngineUnavailable("server snapshot role required")
        budget = _budget(settings, container_limit_mib)
        # An API projection opens one isolated native 512 MiB snapshot.
        # Reserve that slot from, never add it to, the measured total.
        reserved = 512 if reserve_api_projection and budget >= 1024 else 0
        max_instances = int(settings.engine_max_instances)
        pg_reserved = (
            512
            if reserve_federated
            and container_limit_mib is not None
            and budget - reserved >= 1024
            and max_instances >= 2
            else 0
        )
        limits = CacheLimits(
            memory_budget_mib=budget - reserved - pg_reserved,
            max_instances=max_instances - int(bool(pg_reserved)),
            tenant_concurrency=int(settings.engine_tenant_concurrency),
        )
        cache = InstanceCache(limits)
        try:
            max_pending = min(256, limits.max_instances * limits.tenant_concurrency)
            engine = AsyncSnapshotEngine(
                cache, controller_threads=min(8, max_pending), max_pending=max_pending
            )
            data_dir = Path(settings.data_dir)
            federated = FederatedRuntime(data_dir, extension_dir) if pg_reserved else None
            return cls(data_dir, extension_dir, cache, engine, reserved, federated)
        except Exception:
            cache.close()
            raise

    def activate(self, tenant_id: UUID, generation: int, *, preload: tuple[str, ...] = ()) -> None:
        """Trusted registry activation; paths are derived only from deployment settings."""
        self.cache.activate(
            SnapshotSpec(self.data_dir, self.extension_dir, tenant_id, preload=preload), generation
        )

    def close(self, timeout_s: float = 5) -> bool:
        self.engine.close()
        local_closed = self.cache.close(timeout_s)
        pg_closed = self.federated is None or self.federated.close(timeout_s)
        return local_closed and pg_closed


@dataclass(frozen=True)
class WorkerSnapshotSettings:
    data_dir: Path
    extension_dir: Path
    memory_mib: int
    threads: int
    budget_mib: int

    @classmethod
    def from_settings(
        cls, settings: Settings, extension_dir: Path, *, container_limit_mib: int | None = None
    ) -> WorkerSnapshotSettings:
        if settings.role is not Role.WORKER:
            raise EngineUnavailable("worker snapshot role required")
        budget = _budget(settings, container_limit_mib)
        memory = int(settings.worker_task_memory)
        if memory > budget:
            raise EngineUnavailable("worker task memory exceeds engine budget")
        return cls(
            Path(settings.data_dir), extension_dir, memory, int(settings.worker_threads), budget
        )

    def task(
        self,
        tenant_id: UUID,
        job_id: UUID,
        *,
        memory_mib: int | None = None,
        preload: tuple[str, ...] = (),
    ) -> SnapshotSpec:
        memory = self.memory_mib if memory_mib is None else memory_mib
        if type(memory) is not int or not 256 <= memory <= min(8192, self.budget_mib):
            raise EngineUnavailable("worker task memory exceeds engine budget")
        return SnapshotSpec(
            self.data_dir,
            self.extension_dir,
            tenant_id,
            role="worker",
            job_id=job_id,
            memory_mib=memory,
            threads=self.threads,
            preload=preload,
        )
