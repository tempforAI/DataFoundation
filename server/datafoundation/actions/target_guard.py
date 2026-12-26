"""Fail-closed PostgreSQL action metadata binding before any native action call."""

from __future__ import annotations

import json
from dataclasses import dataclass
from uuid import UUID

from datafoundation.connect.direct_generation import (
    binding_identity,
    invalid_originals,
    original_discovery,
)
from datafoundation.connect.direct_types import engine_type
from datafoundation.connect.native_identity import BoundIdentity, parse_bound
from datafoundation.store import Row, Tx

from .params import ActionFailure


@dataclass(frozen=True)
class RegisteredTarget:
    row: Row
    columns: tuple[Row, ...]


async def current_target(
    tx: Tx,
    tenant: UUID,
    source: UUID,
    version: int,
    schema: str,
    table: str,
) -> tuple[Row, tuple[Row, ...], tuple[RegisteredTarget, ...], BoundIdentity]:
    """Current complete source discovery and any direct registration proofs.

    Old generationless registrations must not be treated as an unregistered
    table. Configuration change or unresolved drift blocks action definition,
    preview and execution before any source credential/native operation.
    """
    obj = await tx.fetchrow(
        """SELECT o.id,o.primary_key,o.object_kind,o.table_engine,o.native_identity::text
        FROM df.sources s JOIN df.source_discoveries d
          ON d.source_id=s.id AND d.tenant_id=s.tenant_id
        JOIN df.source_objects o ON o.discovery_id=d.id AND o.tenant_id=s.tenant_id
        WHERE s.id=$1 AND s.type='postgresql' AND s.lifecycle='enabled'
          AND s.connectivity_status='ok' AND s.discovery_status='succeeded'
          AND s.config_version=$2 AND s.connectivity_config_version=$2
          AND d.id=(SELECT id FROM df.source_discoveries WHERE source_id=s.id
            ORDER BY seq DESC LIMIT 1)
          AND d.config_version=$2 AND d.status='succeeded' AND NOT d.truncated
          AND o.schema_name=$3 AND o.object_name=$4 AND o.object_kind='table' AND NOT o.hidden
        FOR SHARE OF s,d,o""",
        source,
        version,
        schema,
        table,
    )
    if obj is None:
        raise ActionFailure("action_sql_forbidden")
    actual = parse_bound(obj["native_identity"], version)
    if actual is None:
        raise ActionFailure("action_changed")
    observed = await tx.fetch(
        """SELECT name,logical_type,native_type FROM df.source_object_columns
        WHERE object_id=$1 ORDER BY ordinal LIMIT 1001""",
        obj["id"],
    )
    if not observed or len(observed) > 1000:
        raise ActionFailure("action_sql_forbidden")
    physical_cols = {r["name"]: r for r in observed}
    rows = await tx.fetch(
        """SELECT id,physical::text,origin,schema_drift,upstream_deleted,required_filters
        FROM df.datasets WHERE source_id=$1 AND kind='federated'
        AND (origin='view_sql' OR (physical->>'schema'=$2 AND physical->>'table'=$3))
        ORDER BY id LIMIT 2001 FOR SHARE""",
        source,
        schema,
        table,
    )
    if len(rows) > 2000:
        raise ActionFailure("action_changed")
    registered = []
    for row in rows:
        physical = json.loads(row["physical"])
        bound = binding_identity(physical, version)
        original = original_discovery(physical, version)
        if (
            row["origin"] != "table"
            or row["schema_drift"] is not None
            or row["upstream_deleted"]
            or bound is None
            or original is None
            or bound != actual
            or physical["schema"] != schema
            or physical["table"] != table
        ):
            raise ActionFailure("action_changed")
        if await invalid_originals(tx, tenant, source, version, {original}):
            raise ActionFailure("action_changed")
        columns = await tx.fetch(
            """SELECT id,name,source_column,logical_type,engine_type,sensitivity,removed_at,
            sensitivity_pending,suspected_credential,is_system FROM df.dataset_columns
            WHERE dataset_id=$1 ORDER BY ordinal,id LIMIT 10001 FOR SHARE""",
            row["id"],
        )
        if len(columns) > 10000:
            raise ActionFailure("action_changed")
        active = set()
        for col in columns:
            if col["removed_at"] is not None or col["is_system"]:
                continue
            raw = col["source_column"] or col["name"]
            found = physical_cols.get(raw)
            if (
                raw in active
                or found is None
                or col["logical_type"] != found["logical_type"]
                or col["engine_type"] != engine_type(found["logical_type"], found["native_type"])
            ):
                raise ActionFailure("action_changed")
            active.add(raw)
        if not active:
            raise ActionFailure("action_changed")
        registered.append(RegisteredTarget(row, tuple(columns)))
    return obj, tuple(observed), tuple(registered), actual
