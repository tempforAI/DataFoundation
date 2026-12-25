"""Publish immutable files and opt-in non-secret guarded PG metadata.

No remote attach, arbitrary path, credential or user SQL is accepted here.
"""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from datafoundation.config import Settings
from datafoundation.engine.factory import EngineUnavailable
from datafoundation.engine.file_views import FileBinding, FileIdentity, inspect_file, relative_file
from datafoundation.policy.decision import DatasetSpec
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Tx

from .pg_publisher import collect_postgres_entries
from .registry import MountedDataset, TrustedCatalogRegistry
from .rewrite import CatalogEntry, GatewayError


@dataclass(frozen=True)
class _Published:
    policy_version: int
    digest: str
    generation: int


async def collect_file_entries(
    tx: Tx, tenant: UUID, snapshot: Snapshot, root: Path
) -> tuple[dict[str, MountedDataset], list[list[Any]], list[Any]]:
    """Trusted snapshot bindings for server and isolated worker execution."""
    if snapshot.principal.tenant_id != tenant:
        raise GatewayError("engine_unavailable", "invalid publisher tenant")
    rows = await tx.fetch(
        """SELECT d.id,d.name,d.space,d.updated_at,d.physical::text,
            d.required_filters,d.row_estimate,
            f.id AS version_id,f.source_id,s.type AS source_type,f.status
        FROM df.datasets d JOIN df.file_versions f
          ON f.tenant_id=d.tenant_id AND f.id::text=d.physical->>'file_version_id'
        JOIN df.sources s ON s.tenant_id=f.tenant_id AND s.id=f.source_id
        WHERE d.tenant_id=$1 AND d.kind='lake' AND d.storage='file_snapshot'
          AND d.origin='upload' AND d.source_id IS NULL AND d.space='raw'
          AND s.type='file' AND f.status='ready'
        ORDER BY d.id LIMIT 2001""",
        tenant,
    )
    if len(rows) > 2000:
        raise GatewayError("engine_unavailable", "snapshot catalog limit")
    sources = await tx.fetch(
        """SELECT id,config_version FROM df.sources WHERE tenant_id=$1 AND lifecycle='enabled'
        ORDER BY id LIMIT 51""",
        tenant,
    )
    if len(sources) > 50:
        raise GatewayError("engine_unavailable", "source catalog limit")
    datasets = {ds.id: ds for ds in snapshot.datasets}
    entries: dict[str, MountedDataset] = {}
    fingerprints = []
    for row in rows:
        ds: DatasetSpec | None = datasets.get(row["id"])
        if (
            ds is None
            or ds.tenant_id != tenant
            or ds.name != row["name"]
            or ds.space != row["space"]
        ):
            continue
        try:
            raw = json.loads(row["physical"])
            relative = relative_file(tenant, row["source_id"], row["version_id"], ds.name)
            if raw != {"file_version_id": str(row["version_id"]), "path": str(relative)}:
                raise EngineUnavailable("snapshot metadata mismatch")
            identity = inspect_file(root, relative)
            binding = FileBinding(
                root, tenant, row["source_id"], row["version_id"], ds.id, ds.name, identity
            )
        except (EngineUnavailable, ValueError, TypeError):
            # An invalid or absent file is never published. A previously
            # running old instance is invalidated when the digest changes.
            continue
        key = f"{ds.space}.{ds.name}"
        entries[key] = MountedDataset(
            CatalogEntry(
                ds,
                ("temp", "main", binding.name),
                tuple(row["required_filters"]),
                False,
                row["row_estimate"],
            ),
            row["updated_at"],
            None,
            binding,
        )
        fingerprints.append(
            [
                key,
                str(ds.id),
                row["updated_at"].isoformat(),
                str(relative),
                identity.device,
                identity.inode,
                identity.size,
                identity.mtime_ns,
                identity.ctime_ns,
            ]
        )
    return entries, fingerprints, list(sources)


class FileCatalogPublisher:
    """Tenant generation derived from trusted metadata plus immutable file identity."""

    def __init__(self, registry: TrustedCatalogRegistry, settings: Settings | None = None) -> None:
        self.registry = registry
        self.settings = settings
        self._lock = threading.Lock()
        self._published: dict[UUID, _Published] = {}
        self._identities: dict[UUID, dict[str, FileIdentity]] = {}

    async def refresh(self, tx: Tx, tenant: UUID, snapshot: Snapshot) -> None:
        if snapshot.principal.tenant_id != tenant:
            raise GatewayError("engine_unavailable", "invalid publisher tenant")
        root = self.registry.runtime.data_dir
        entries, fingerprints, sources = await collect_file_entries(tx, tenant, snapshot, root)
        if self.registry.runtime.federated is not None and self.settings is not None:
            remote, remote_fingerprints = await collect_postgres_entries(
                tx, tenant, snapshot, self.settings
            )
            if entries.keys() & remote.keys():
                raise GatewayError("engine_unavailable", "ambiguous catalog binding")
            entries.update(remote)
            fingerprints.extend(remote_fingerprints)
        policy_version = snapshot.principal.policy_version
        digest = hashlib.sha256(
            json.dumps(
                [
                    policy_version,
                    [[str(r["id"]), r["config_version"]] for r in sources],
                    fingerprints,
                ],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        with self._lock:
            known = self._identities.get(tenant, {})
            observed = {
                str(entry.file.relative): entry.file.identity
                for entry in entries.values()
                if entry.file is not None
            }
            for path, identity in observed.items():
                if path in known and known[path] != identity:
                    # Keep identity history even when the dataset temporarily
                    # disappears from metadata; never re-admit a changed version.
                    raise GatewayError("engine_unavailable", "immutable snapshot changed")
            if len(known.keys() | observed.keys()) > 4000:
                raise GatewayError("engine_unavailable", "snapshot identity history limit")
            previous = self._published.get(tenant)
            if previous is not None:
                if policy_version < previous.policy_version:
                    raise GatewayError("engine_unavailable", "stale registry snapshot")
                if digest == previous.digest:
                    return
                generation = previous.generation + 1
            else:
                try:
                    generation = self.registry.snapshot(tenant).generation + 1
                except GatewayError:
                    generation = 1
            self.registry.publish(tenant, generation, entries)
            self._published[tenant] = _Published(policy_version, digest, generation)
            self._identities[tenant] = {**known, **observed}
