"""Server-only P110 composition with measured cgroup memory bound."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from datafoundation.config import Settings
from datafoundation.engine.runtime import ServerSnapshotRuntime
from datafoundation.store import Database

from .file_publisher import FileCatalogPublisher
from .registry import TrustedCatalogRegistry
from .service import QueryService


def container_memory_mib() -> int | None:
    # Linux container v2, then v1. Never use host RAM as a container limit.
    for path in (
        Path("/sys/fs/cgroup/memory.max"),
        Path("/sys/fs/cgroup/memory/memory.limit_in_bytes"),
    ):
        try:
            value = path.read_text().strip()
            if value.isascii() and value.isdigit() and 1024 * 1024 <= int(value) < 2**60:
                return int(value) // (1024 * 1024)
        except OSError:
            continue
    return None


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
) -> QueryAssembly:
    runtime = ServerSnapshotRuntime.from_settings(
        settings,
        extension_dir,
        container_limit_mib=container_limit_mib,
        reserve_api_projection=reserve_api_projection,
    )
    try:
        registry = TrustedCatalogRegistry(
            runtime, max_catalogs=min(256, max(4, int(settings.engine_max_instances) * 4))
        )
        publisher = FileCatalogPublisher(registry)
        return QueryAssembly(runtime, QueryService(db, registry, publisher=publisher))
    except BaseException:
        runtime.close()
        raise
