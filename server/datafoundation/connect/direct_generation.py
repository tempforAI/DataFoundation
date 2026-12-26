"""Validation of immutable direct registration generation evidence.

The source's current complete catalog is checked independently. A periodic
same-config rediscovery need not recreate the registration. Legacy or stale
bindings are never interpreted as unregistered objects to bypass policy.
"""

from __future__ import annotations

import json
from uuid import UUID

from datafoundation.store import Tx

from .native_identity import BoundIdentity, parse_bound


def original_discovery(physical: object, current_version: int) -> UUID | None:
    try:
        raw = json.loads(physical) if isinstance(physical, str) else physical
        if (
            not isinstance(raw, dict)
            or set(raw) != {"schema", "table", "config_version", "discovery_id", "native_identity"}
            or type(raw["config_version"]) is not int
            or raw["config_version"] != current_version
            or not all(isinstance(raw[key], str) and raw[key] for key in ("schema", "table"))
            or not isinstance(raw["discovery_id"], str)
            or parse_bound(raw["native_identity"], current_version) is None
        ):
            return None
        evidence = UUID(raw["discovery_id"])
        return evidence if str(evidence) == raw["discovery_id"] else None
    except (TypeError, ValueError):
        return None


def binding_identity(physical: object, version: int) -> BoundIdentity | None:
    if original_discovery(physical, version) is None:
        return None
    raw = json.loads(physical) if isinstance(physical, str) else physical
    return parse_bound(raw["native_identity"], version) if isinstance(raw, dict) else None


async def invalid_originals(
    tx: Tx, tenant: UUID, source: UUID, version: int, ids: set[UUID]
) -> set[UUID]:
    """Retained original evidence must match; ordinary retention may prune it.

    This never makes missing physical evidence valid: callers first require
    the canonical ID persisted by the explicit registration transaction.
    """
    if not ids:
        return set()
    rows = await tx.fetch(
        """SELECT id,source_id,config_version,status,truncated FROM df.source_discoveries
        WHERE tenant_id=$1 AND id=ANY($2::uuid[])""",
        tenant,
        list(ids),
    )
    return {
        row["id"]
        for row in rows
        if row["source_id"] != source
        or row["config_version"] != version
        or row["status"] != "succeeded"
        or row["truncated"]
    }
