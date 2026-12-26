"""Trusted mounted catalog publication; no user input or mounting side effects."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from uuid import UUID

from datafoundation.connect.native_identity import BoundIdentity
from datafoundation.connect.postgres_guard import guarded_relation
from datafoundation.engine.file_views import FileBinding
from datafoundation.engine.runtime import ServerSnapshotRuntime

from .rewrite import CatalogEntry, GatewayError


@dataclass(frozen=True)
class PostgresBinding:
    """Only non-secret current metadata, never a prepared source or credential."""

    tenant: UUID
    source: UUID
    dataset: UUID
    version: int
    native_identity: BoundIdentity = field(repr=False)


@dataclass(frozen=True)
class MountedDataset:
    entry: CatalogEntry
    dataset_updated_at: datetime
    source_version: int | None = None
    file: FileBinding | None = None
    postgres: PostgresBinding | None = None


@dataclass(frozen=True)
class MountedCatalog:
    generation: int
    entries: Mapping[str, MountedDataset] = field(repr=False)


class TrustedCatalogRegistry:
    """The server's mount/provisioning layer alone may publish a generation."""

    def __init__(self, runtime: ServerSnapshotRuntime, *, max_catalogs: int = 64) -> None:
        if type(max_catalogs) is not int or not 1 <= max_catalogs <= 256:
            raise ValueError("catalog limit invalid")
        self.runtime = runtime
        self._max_catalogs = max_catalogs
        self._lock = threading.Lock()
        self._catalogs: dict[UUID, MountedCatalog] = {}

    def publish(self, tenant: UUID, generation: int, entries: Mapping[str, MountedDataset]) -> None:
        if not isinstance(tenant, UUID) or type(generation) is not int or generation < 0:
            raise GatewayError("engine_unavailable", "invalid registry generation")
        copied = dict(entries)
        if any(
            entry.entry.dataset.tenant_id != tenant
            or key != f"{entry.entry.dataset.space}.{entry.entry.dataset.name}"
            or entry.dataset_updated_at.tzinfo is None
            or (
                entry.entry.physical[0] == "temp"
                and (
                    entry.file is None
                    or entry.file.tenant != tenant
                    or entry.file.dataset_id != entry.entry.dataset.id
                    or entry.file.name != entry.entry.physical[2]
                )
            )
            or (
                entry.file is not None and entry.entry.physical != ("temp", "main", entry.file.name)
            )
            or (
                entry.postgres is not None
                and (
                    self.runtime.federated is None
                    or entry.file is not None
                    or entry.postgres.tenant != tenant
                    or entry.postgres.dataset != entry.entry.dataset.id
                    or entry.postgres.version != entry.source_version
                    or entry.postgres.native_identity.config_version != entry.postgres.version
                    or entry.entry.physical != guarded_relation(entry.entry.dataset.id)
                )
            )
            or (
                entry.entry.physical == guarded_relation(entry.entry.dataset.id)
                and entry.postgres is None
            )
            for key, entry in copied.items()
        ):
            raise GatewayError("engine_unavailable", "invalid registry tenant")
        with self._lock:
            existing = self._catalogs.get(tenant)
            if existing is None and len(self._catalogs) >= self._max_catalogs:
                raise GatewayError("engine_busy", "catalog admission limit")
            if existing is not None and generation <= existing.generation:
                if generation == existing.generation and copied == dict(existing.entries):
                    return
                raise GatewayError("engine_unavailable", "registry generation not increasing")
            # Activation only establishes snapshot instance intent. The actual
            # product attach/mount planner is a separate explicitly trusted input.
            self.runtime.activate(tenant, generation)
            self._catalogs[tenant] = MountedCatalog(generation, MappingProxyType(copied))

    def snapshot(self, tenant: UUID) -> MountedCatalog:
        with self._lock:
            found = self._catalogs.get(tenant)
            if found is None:
                raise GatewayError("engine_unavailable", "tenant registry unavailable")
            return found

    def current(self, tenant: UUID, generation: int) -> bool:
        with self._lock:
            found = self._catalogs.get(tenant)
            return found is not None and found.generation == generation
