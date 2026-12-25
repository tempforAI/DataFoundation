"""Atomic, tenant-scoped drift marking for direct database table registrations.

The caller holds the tenant write lock before source/batch/lease locks.
No remote I/O, source values/names or raw data are written to notifications.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import UUID

from datafoundation.jobs.errors import JobFailed
from datafoundation.store import Tx

from .native_identity import BoundIdentity, parse_bound

MAX_DATASETS = 10_000
MAX_COLUMNS = 100_000


@dataclass(frozen=True)
class Change:
    table_removed: bool = False
    primary_key_changed: bool = False
    columns_added: bool = False
    native_identity_changed: bool = False
    removed: frozenset[str] = field(default_factory=frozenset)
    typed: frozenset[str] = field(default_factory=frozenset)


def changes(diff: dict[str, Any]) -> dict[tuple[str, str], Change]:
    # A truncated/partial comparison cannot justify invalidation or deletion.
    if diff.get("complete") is not True:
        return {}
    result = {tuple(key): Change(table_removed=True) for key in diff["tables_removed"]}
    for item in diff["columns_changed"]:
        result[(item["schema"], item["table"])] = Change(
            primary_key_changed=item.get("primary_key_changed") is True,
            columns_added=bool(item["columns_added"]),
            native_identity_changed=item.get("native_identity_changed") is True,
            removed=frozenset(item["columns_removed"]),
            typed=frozenset(item["types_changed"]),
        )
    return result


def _old_ids(old: dict[str, Any], key: str) -> set[UUID]:
    raw = old.get(key)
    if not isinstance(raw, list) or len(raw) > 1000:
        return set()
    result = set()
    for value in raw:
        if isinstance(value, str):
            try:
                result.add(UUID(value))
            except ValueError:
                continue
    return result


def drift_details(
    old: object,
    discovery: UUID,
    change: Change,
    removed: set[UUID],
    typed: set[UUID],
) -> dict[str, Any]:
    # Keep earlier unresolved invalidation until an explicit dataset refresh.
    # Only own UUID fields and booleans are ever carried forward, not raw JSON.
    prior = old if isinstance(old, dict) and old.get("reason") == "source_schema_changed" else {}
    removed |= _old_ids(prior, "removed_column_ids")
    typed |= _old_ids(prior, "changed_type_column_ids")
    if len(removed) > 1000 or len(typed) > 1000:
        raise JobFailed("discovery_snapshot_limit")
    return {
        "reason": "source_schema_changed",
        "discovery_id": str(discovery),
        "table_removed": change.table_removed or prior.get("table_removed") is True,
        "primary_key_changed": change.primary_key_changed
        or prior.get("primary_key_changed") is True,
        "columns_added": change.columns_added or prior.get("columns_added") is True,
        "removed_column_ids": sorted(str(value) for value in removed),
        "changed_type_column_ids": sorted(str(value) for value in typed),
        **(
            {"native_identity_changed": True}
            if change.native_identity_changed or prior.get("native_identity_changed") is True
            else {}
        ),
    }


async def mark_drift(
    tx: Tx,
    tenant: UUID,
    source: UUID,
    discovery: UUID,
    diff: dict[str, Any],
    *,
    current: Mapping[tuple[str, str], frozenset[str]] | None = None,
    current_identity: Mapping[tuple[str, str], BoundIdentity | None] | None = None,
) -> None:
    affected = changes(diff)
    if not affected and current is None:
        return
    datasets = await tx.fetch(
        """SELECT id,owner_id,physical->>'schema' AS schema_name,
        physical->>'table' AS table_name,physical->'native_identity' AS bound_native,
        schema_drift::text
        FROM df.datasets WHERE tenant_id=$1 AND source_id=$2
        AND kind='federated' AND origin='table'
        ORDER BY id LIMIT 10001 FOR UPDATE""",
        tenant,
        source,
    )
    if len(datasets) > MAX_DATASETS:
        raise JobFailed("discovery_snapshot_limit")
    matched = {}
    for row in datasets:
        key = (row["schema_name"], row["table_name"])
        if not all(isinstance(value, str) and value for value in key):
            continue
        change = affected.get(key)
        if change is None and current is None:
            continue
        change = change or Change()
        if current is not None and key not in current:
            change = replace(change, table_removed=True)
        # Legacy NULL or temporarily unknown identity must not be auto-bound
        # or destructive by itself. Only two actual confirmed identities
        # establish a replacement; in that case all old column grants retire.
        expected = parse_bound(row.get("bound_native"))
        observed = current_identity.get(key) if current_identity is not None else None
        change = replace(
            change,
            native_identity_changed=(
                expected is not None and observed is not None and expected != observed
            ),
        )
        matched[row["id"]] = (row, change, current.get(key) if current is not None else None)
    if not matched:
        return
    columns = await tx.fetch(
        """SELECT id,dataset_id,name,source_column,removed_at FROM df.dataset_columns
        WHERE tenant_id=$1 AND dataset_id=ANY($2::uuid[]) AND NOT is_system
        ORDER BY dataset_id,id LIMIT 100001 FOR UPDATE""",
        tenant,
        list(matched),
    )
    if len(columns) > MAX_COLUMNS:
        raise JobFailed("discovery_snapshot_limit")
    removed: dict[UUID, set[UUID]] = {}
    typed: dict[UUID, set[UUID]] = {}
    for column in columns:
        dataset = column["dataset_id"]
        if column.get("removed_at") is not None:
            continue
        _, change, actual = matched[dataset]
        physical = column["source_column"] or column["name"]
        if (
            change.table_removed
            or change.native_identity_changed
            or physical in change.removed
            or (actual is not None and physical not in actual)
        ):
            removed.setdefault(dataset, set()).add(column["id"])
        if physical in change.typed:
            typed.setdefault(dataset, set()).add(column["id"])
    updated = False
    for dataset, (row, change, _) in matched.items():
        deleted = removed.get(dataset, set())
        type_changed = typed.get(dataset, set())
        prior = json.loads(row["schema_drift"]) if row["schema_drift"] else None
        if not (
            deleted
            or type_changed
            or change.table_removed
            or change.native_identity_changed
            or change.primary_key_changed
            or change.columns_added
        ):
            continue
        details = drift_details(
            prior,
            discovery,
            change,
            set(deleted),
            set(type_changed),
        )
        if (
            not deleted
            and isinstance(prior, dict)
            and all(
                prior.get(key) == value for key, value in details.items() if key != "discovery_id"
            )
        ):
            # The existing drift already demands review. Repeated observations,
            # including a returned previously removed column, are not new alerts.
            continue
        updated = True
        if deleted:
            # Never automatically resurrect a removed column/grant when its
            # source name returns. An explicit refresh is a separate operation.
            await tx.execute(
                """UPDATE df.dataset_columns SET removed_at=clock_timestamp(),
                updated_at=clock_timestamp() WHERE tenant_id=$1 AND dataset_id=$2
                AND id=ANY($3::uuid[]) AND removed_at IS NULL""",
                tenant,
                dataset,
                list(deleted),
            )
        await tx.execute(
            """UPDATE df.datasets SET schema_drift=$3::jsonb,
            updated_at=clock_timestamp() WHERE tenant_id=$1 AND id=$2""",
            tenant,
            dataset,
            json.dumps(details),
        )
        await tx.execute(
            """INSERT INTO df.notifications(tenant_id,user_id,kind,title,body,link,
            ref_type,ref_id,dedupe_key)
            SELECT $1,$2,'schema_drift','数据集结构发生变化',
              '源结构有变更，请检查发现记录并刷新数据集。',$3,'dataset',$4,$5
            WHERE EXISTS(SELECT 1 FROM df.org_members
              WHERE tenant_id=$1 AND id=$2 AND status='active')
            ON CONFLICT(tenant_id,user_id,dedupe_key)
            WHERE dedupe_key IS NOT NULL DO NOTHING""",
            tenant,
            row["owner_id"],
            f"/app/datasets/{dataset}",
            str(dataset),
            f"schema-drift:{dataset}:{discovery}",
        )
    # Invalidate every cached policy snapshot and published generation in the
    # same transaction as removed_at, dataset updated_at and owner notification.
    if not updated:
        return
    await tx.execute(
        """UPDATE df.tenants SET policy_version=policy_version+1,
        updated_at=clock_timestamp() WHERE id=$1""",
        tenant,
    )
