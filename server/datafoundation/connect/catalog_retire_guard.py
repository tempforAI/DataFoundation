"""Metadata-only retirement authorization; never expands data permissions."""

from __future__ import annotations

import json

from datafoundation.connect.direct_generation import binding_identity
from datafoundation.connect.native_identity import parse_bound
from datafoundation.policy.decision import Decision
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Row, Tx


def direct_metadata(row: Row) -> bool:
    return (
        row["kind"] == "federated"
        and row["origin"] == "table"
        and row["storage"] is None
        and row["source_id"] is not None
    )


async def can_retire(
    tx: Tx,
    snapshot: Snapshot,
    row: Row,
    discover: Decision,
    manage: Decision,
    *,
    feature_granted: bool,
) -> bool:
    if not feature_granted or not discover.discoverable or not direct_metadata(row):
        return False
    if manage.allowed:
        return True
    # The real tenant account owner has implicit resource administration, but
    # data policy deliberately denies manage when every column is hidden. Only
    # a proven dead registration with no active real column can be retired.
    p = snapshot.principal
    if p.kind != "member" or p.account_role != "owner" or manage.reason != "all_columns_hidden":
        return False
    if await tx.fetchval(
        """SELECT EXISTS(SELECT 1 FROM df.dataset_columns WHERE dataset_id=$1
        AND removed_at IS NULL AND NOT is_system)""",
        row["id"],
    ):
        return False
    source = await tx.fetchrow(
        "SELECT type,config_version FROM df.sources WHERE id=$1 FOR SHARE",
        row["source_id"],
    )
    if source is None or source["type"] != "postgresql":
        return False
    version = source["config_version"]
    physical = json.loads(row["physical"])
    bound = binding_identity(physical, version)
    if bound is None:
        # Actual legacy evidence absent, invalid or bound to another config.
        return True
    latest = await tx.fetchrow(
        """SELECT id,status,config_version,truncated FROM df.source_discoveries
        WHERE source_id=$1 ORDER BY seq DESC LIMIT 1 FOR SHARE""",
        row["source_id"],
    )
    if (
        latest is None
        or latest["status"] != "succeeded"
        or latest["truncated"]
        or latest["config_version"] != version
    ):
        # A temporary outage/partial discovery is not a proof of dead identity.
        return False
    obj = await tx.fetchrow(
        """SELECT native_identity::text,object_kind,hidden FROM df.source_objects
        WHERE discovery_id=$1 AND schema_name=$2 AND object_name=$3 FOR SHARE""",
        latest["id"],
        physical["schema"],
        physical["table"],
    )
    return (
        obj is None
        or obj["object_kind"] != "table"
        or parse_bound(obj["native_identity"], version) != bound
    )
