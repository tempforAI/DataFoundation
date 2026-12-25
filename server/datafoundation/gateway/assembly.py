"""Server-only P110 composition with measured cgroup memory bound."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from datafoundation.config import Settings
from datafoundation.engine.resources import measured_memory_limit_bytes
from datafoundation.engine.runtime import ServerSnapshotRuntime
from datafoundation.store import Database

from .file_publisher import FileCatalogPublisher
from .registry import TrustedCatalogRegistry
from .service import QueryService


def container_memory_mib() -> int | None:
    value = measured_memory_limit_bytes()
    return value // (1024 * 1024) if value is not None and value >= 1024 * 1024 else None


@dataclass(frozen=True)
class QueryAssembly:
    runtime: ServerSnapshotRuntime
    service: QueryService

    def close(self) -> bool:
        return self.runtime.close()


def create_query_assembly(
    settings: Settings,
    db: Database,
    extension_dir: Path,
    *,
    container_limit_mib: int | None = None,
    reserve_api_projection: bool = False,
    reserve_federated: bool = False,
) -> QueryAssembly:
    runtime = ServerSnapshotRuntime.from_settings(
        settings,
        extension_dir,
        container_limit_mib=container_limit_mib,
        reserve_api_projection=reserve_api_projection,
        reserve_federated=reserve_federated and settings.deploy_mode == "single",
    )
    try:
        registry = TrustedCatalogRegistry(
            runtime, max_catalogs=min(256, max(4, int(settings.engine_max_instances) * 4))
        )
        publisher = FileCatalogPublisher(registry, settings=settings)
        return QueryAssembly(
            runtime, QueryService(db, registry, publisher=publisher, settings=settings)
        )
    except BaseException:
        runtime.close()
        raise
