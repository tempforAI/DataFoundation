"""Metadata-only candidates for the actually reserved PostgreSQL runtime.

No source password, DNS, network connection, native allocation, or source
values in the shared tenant registry. Every execution must independently
prepare its exact current verified source binding and guarded native statement.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from datafoundation.config import Settings
from datafoundation.connect import postgres_tls
from datafoundation.connect.native_identity import parse_bound
from datafoundation.connect.postgres_attach import _ALIAS, _NAME
from datafoundation.connect.postgres_guard import guarded_relation
from datafoundation.connect.source import PostgresConfig, parse_database_config
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Tx

from .registry import MountedDataset, PostgresBinding
from .rewrite import CatalogEntry, GatewayError


async def collect_postgres_entries(
    tx: Tx,
    tenant: UUID,
    snapshot: Snapshot,
    settings: Settings,
) -> tuple[dict[str, MountedDataset], list[list[Any]]]:
    if snapshot.principal.tenant_id != tenant:
        raise GatewayError("engine_unavailable", "invalid publisher tenant")
    if settings.deploy_mode != "single":
        return {}, []
    rows = await tx.fetch(
        """SELECT d.id,d.updated_at,d.physical::text,d.required_filters,d.row_estimate,
            s.id AS source,s.key,s.config::text,s.config_version,s.credential_version,
            s.updated_at AS source_stamp,latest.id AS latest,o.native_identity::text
        FROM df.datasets d JOIN df.sources s ON s.tenant_id=d.tenant_id AND s.id=d.source_id
        JOIN LATERAL (SELECT id,config_version,truncated FROM df.source_discoveries
            WHERE tenant_id=s.tenant_id AND source_id=s.id AND status='succeeded'
            ORDER BY seq DESC LIMIT 1) latest ON NOT latest.truncated
            AND latest.config_version=s.config_version
        JOIN df.source_objects o ON o.tenant_id=d.tenant_id AND o.discovery_id=latest.id
            AND o.schema_name=d.physical->>'schema' AND o.object_name=d.physical->>'table'
            AND o.object_kind='table'
        WHERE d.tenant_id=$1 AND d.kind='federated' AND d.origin='table'
            AND d.schema_drift IS NULL AND s.type='postgresql' AND s.lifecycle='enabled'
            AND s.connectivity_status='ok' AND s.connectivity_config_version=s.config_version
            AND s.max_concurrency>=2 AND o.native_identity IS NOT NULL
        ORDER BY d.id LIMIT 2001""",
        tenant,
    )
    if len(rows) > 2000:
        raise GatewayError("engine_unavailable", "source catalog limit")
    datasets = {ds.id: ds for ds in snapshot.datasets}
    entries: dict[str, MountedDataset] = {}
    fingerprints: list[list[Any]] = []
    for row in rows:
        ds = datasets.get(row["id"])
        if ds is None or ds.tenant_id != tenant:
            continue
        try:
            physical = json.loads(row["physical"])
            version = row["config_version"]
            config = parse_database_config("postgresql", "single", json.loads(row["config"]))
            bound = parse_bound(physical.get("native_identity"), version)
            if (
                not isinstance(config, PostgresConfig)
                or not postgres_tls.federated_tls_supported(config)
                or len(config.schemas) != 1
                or not all(
                    _NAME.fullmatch(v)
                    for v in (config.database, config.username, config.schemas[0])
                )
                or config.schemas[0].startswith("pg_")
                or config.schemas[0] in {"df", "information_schema"}
                or not _ALIAS.fullmatch(f"src_{row['key']}")
                or set(physical)
                != {"schema", "table", "config_version", "discovery_id", "native_identity"}
                or type(physical["config_version"]) is not int
                or physical["config_version"] != version
                or str(UUID(physical["discovery_id"])) != physical["discovery_id"]
                or physical["schema"] != config.schemas[0]
                or not _NAME.fullmatch(physical["table"])
                or bound is None
                or parse_bound(row["native_identity"], version) != bound
            ):
                continue
        except (ValueError, TypeError, AttributeError, KeyError):
            continue
        name = f"{ds.space}.{ds.name}"
        pg = PostgresBinding(tenant, row["source"], ds.id, version, bound)
        entries[name] = MountedDataset(
            CatalogEntry(
                ds,
                guarded_relation(ds.id),
                tuple(row["required_filters"]),
                False,
                row["row_estimate"],
            ),
            row["updated_at"],
            version,
            postgres=pg,
        )
        fingerprints.append(
            [
                name,
                str(ds.id),
                str(pg.source),
                version,
                row["credential_version"],
                row["source_stamp"].isoformat(),
                row["updated_at"].isoformat(),
                str(row["latest"]),
                bound.json(),
            ]
        )
    return entries, fingerprints
