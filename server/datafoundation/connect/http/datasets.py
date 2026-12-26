"""HTTP dataset binding and conservative metadata refresh (06 §5.4, 07 §9.5)."""

from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import UUID

from datafoundation.audit.oplog import Actor, record
from datafoundation.connect.repository import SourceConflict
from datafoundation.store import Row, Tx


def endpoint_binding(config: dict[str, Any], version: int, endpoint: str) -> dict[str, object]:
    # A configuration change (including rotation to another upstream account)
    # invalidates previous classification even if every column name is unchanged.
    digest = hashlib.sha256(
        json.dumps(config, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    return {"endpoint": endpoint, "config_version": version, "config_sha256": digest}


def field_types(field: dict[str, Any]) -> tuple[str, str]:
    kind = field["type"]
    if kind == "decimal":
        logical = f"decimal(38,{field.get('scale', 10)})"
        return logical, logical.upper()
    native = {
        "string": "VARCHAR",
        "integer": "BIGINT",
        "float": "DOUBLE",
        "boolean": "BOOLEAN",
        "date": "DATE",
        "timestamp": "TIMESTAMP",
        "timestamptz": "TIMESTAMPTZ",
        "json": "JSON",
    }.get(kind)
    if native is None:
        raise SourceConflict("validation_failed")
    return kind, native


async def register_endpoints(
    tx: Tx,
    tenant: UUID,
    source: UUID,
    user: UUID,
    row: Row,
    config: dict[str, Any],
    *,
    only_endpoint: str | None = None,
) -> None:
    """Caller holds fresh tenant/source management permission and source lock.

    No grants/owner/description are overwritten. On any binding change existing
    fields become pending with at least masked sensitivity; removed fields remain
    addressable by old UUID solely for fail-closed policy evaluation.
    """
    version = int(row["config_version"])
    endpoints = {
        ep["key"]: ep for ep in config.get("read_endpoints", []) if ep.get("as_dataset", True)
    }
    previous = await tx.fetch(
        """SELECT id,name,physical::text,upstream_deleted,schema_drift FROM df.datasets
           WHERE source_id=$1 AND kind='api' FOR UPDATE""",
        source,
    )
    existing: dict[str, Row] = {}
    for item in previous:
        physical = json.loads(item["physical"])
        key = physical.get("endpoint")
        if not isinstance(key, str) or key in existing:
            raise SourceConflict("dataset_name_taken")
        existing[key] = item
    for key, removed in existing.items():
        if (
            (only_endpoint is None or key == only_endpoint)
            and key not in endpoints
            and not removed["upstream_deleted"]
        ):
            await tx.execute(
                """UPDATE df.datasets SET upstream_deleted=true,
                   schema_drift='{"reason":"http_endpoint_removed"}'::jsonb,
                   updated_at=clock_timestamp() WHERE id=$1""",
                removed["id"],
            )
            await tx.execute(
                """UPDATE df.dataset_columns SET removed_at=clock_timestamp(),
                   updated_at=clock_timestamp()
                   WHERE dataset_id=$1 AND removed_at IS NULL""",
                removed["id"],
            )
            await record(
                tx,
                tenant_id=tenant,
                actor=Actor("member", str(user)),
                action="dataset.refresh",
                target_type="dataset",
                target_id=str(removed["id"]),
                detail={"endpoint_removed": True},
            )
    for key, ep in endpoints.items():
        if only_endpoint is not None and key != only_endpoint:
            continue
        binding = endpoint_binding(config, version, key)
        fields = ep.get("fields", [])
        if not isinstance(fields, list):
            raise SourceConflict("validation_failed")
        required = bool(ep.get("params", {}).get("required"))
        drift = None if fields else json.dumps({"reason": "http_fields_not_declared"})
        old = existing.get(key)
        old_secret: set[str] = set()
        if old is None:
            dataset = await tx.fetchval(
                """INSERT INTO df.datasets(tenant_id,space,name,kind,origin,source_id,physical,
                   label,primary_key,api_has_required_params,owner_id,created_by,schema_drift)
                VALUES($1,$2,$3,'api','endpoint',$4,$5::jsonb,$6,$7,$8,$9,$9,$10::jsonb)
                ON CONFLICT(tenant_id,space,name) DO NOTHING RETURNING id""",
                tenant,
                row["key"],
                key,
                source,
                json.dumps(binding),
                ep["name"],
                ep.get("primary_key", []),
                required,
                user,
                drift,
            )
            if not isinstance(dataset, UUID):
                raise SourceConflict("dataset_name_taken")
        else:
            dataset = old["id"]
            # Legacy registrations do not carry binding; conservative re-review.
            if (
                json.loads(old["physical"]) == binding
                and not old["upstream_deleted"]
                and old["schema_drift"] is None
                and fields
            ):
                continue
            old_secret = {
                r["name"]
                for r in await tx.fetch(
                    "SELECT name FROM df.dataset_columns WHERE dataset_id=$1 "
                    "AND sensitivity='secret'",
                    dataset,
                )
            }
            await tx.execute(
                """UPDATE df.datasets SET physical=$2::jsonb,api_has_required_params=$3,
                   upstream_deleted=false,schema_drift=$4::jsonb,updated_at=clock_timestamp()
                   WHERE id=$1""",
                dataset,
                json.dumps(binding),
                required,
                drift,
            )
            await tx.execute(
                """UPDATE df.dataset_columns SET removed_at=COALESCE(removed_at,clock_timestamp()),
                   name='_df_retired_'||replace(id::text,'-',''),is_system=true,
                   updated_at=clock_timestamp() WHERE dataset_id=$1
                   AND left(name,12)<>'_df_retired_'""",
                dataset,
            )
        for ordinal, field in enumerate(fields, 1):
            logical, native = field_types(field)
            # A changed binding gets fresh IDs. Old grants and metadata refer
            # to retired tombstones rather than the new business field.
            await tx.execute(
                """INSERT INTO df.dataset_columns(tenant_id,dataset_id,ordinal,name,label,
                   logical_type,engine_type,sensitivity,sensitivity_pending)
                   VALUES($1,$2,$3,$4,$5,$6,$7,$8,true)
                   ON CONFLICT(tenant_id,dataset_id,name) DO UPDATE SET
                     ordinal=EXCLUDED.ordinal,logical_type=EXCLUDED.logical_type,
                     engine_type=EXCLUDED.engine_type,removed_at=NULL,
                     sensitivity=CASE WHEN df.dataset_columns.sensitivity='secret'
                       THEN 'secret' ELSE 'masked' END,
                     sensitivity_pending=true,updated_at=clock_timestamp()""",
                tenant,
                dataset,
                ordinal,
                field["name"],
                field.get("label", ""),
                logical,
                native,
                "secret"
                if field["name"] in old_secret
                else "internal"
                if old is None
                else "masked",
            )
        if old is None:
            # Only the newly committed registration has this transaction's
            # actual provenance; never backfill an existing/legacy dataset.
            await tx.execute(
                """INSERT INTO df.lineage_edges(tenant_id,from_type,from_id,to_type,to_id,
                   via_type,via_id) VALUES($1,'source',$2,'dataset',$3,'registration',$3)""",
                tenant,
                str(source),
                str(dataset),
            )
        await record(
            tx,
            tenant_id=tenant,
            actor=Actor("member", str(user)),
            action="dataset.create" if old is None else "dataset.refresh",
            target_type="dataset",
            target_id=str(dataset),
            detail={
                "config_version": version,
                "declared_fields": len(fields),
                "pending_review": True,
            },
        )
    await tx.execute("UPDATE df.tenants SET policy_version=policy_version+1 WHERE id=$1", tenant)
