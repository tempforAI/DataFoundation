"""Metadata boundary for a future tier-two quality worker.

Actual current owner, definition, catalog snapshot and job lease are required.
No native writer is registered by this metadata module. A separate reserved
read-only synthetic adapter must establish the actual native aggregate.
An unproved check can report only the genuine unavailable error, never a
passing count. No result from this module releases a downstream task.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import cast
from uuid import UUID

from datafoundation.engine.lake_sync_append import LakeAppendInvalid, LakeTarget
from datafoundation.gateway.rewrite import CatalogEntry
from datafoundation.jobs import queue
from datafoundation.pipeline.quality_plan import QualityPlan, compile_quality
from datafoundation.pipeline.quality_result import (
    QualityInvalid,
    RuleKind,
    Threshold,
    parse_threshold,
)
from datafoundation.policy.decision import DatasetSpec, PolicyError
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Database, Tx
from datafoundation.tenancy.features import expand_features


@dataclass(frozen=True)
class QualityBinding:
    tenant_id: UUID
    rule_id: UUID
    dataset_id: UUID
    job_id: UUID
    owner_id: UUID
    rule_updated_at: datetime
    dataset_updated_at: datetime
    policy_version: int
    org_authz_version: int
    snapshot_id: int
    job_attempt: int
    started_at: datetime
    digest: str


@dataclass(frozen=True)
class NativeQualityBinding:
    target: LakeTarget = field(repr=False)
    sync_id: UUID
    run_id: UUID
    mode: str
    sync_updated_at: datetime
    run_finished_at: datetime


@dataclass(frozen=True)
class PreparedQuality:
    binding: QualityBinding
    plan: QualityPlan = field(repr=False)
    dataset: DatasetSpec = field(repr=False)
    threshold: Threshold = field(repr=False)
    native: NativeQualityBinding | None = field(repr=False)


def _document(raw: object) -> dict[str, object]:
    try:
        value = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        raise QualityInvalid() from None
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise QualityInvalid()
    return dict(value)


def _native_target(ds: DatasetSpec, physical: object) -> LakeTarget | None:
    """Only already persisted server-owned initial identity; never discover/rebind."""
    if ds.space != "raw":
        return None
    try:
        doc = _document(physical)
        if set(doc) != {"native_identity"}:
            return None
        value = doc["native_identity"]
        if not isinstance(value, dict) or set(value) != {"schema_id", "table_id", "table_uuid"}:
            return None
        raw = value["table_uuid"]
        if type(raw) is not str:
            return None
        uid = UUID(raw)
        if str(uid) != raw:
            return None
        # asyncpg UUID is a UUID-compatible driver subclass; the native
        # proof deliberately requires the canonical stdlib UUID type.
        return LakeTarget(
            UUID(str(ds.tenant_id)),
            UUID(str(ds.id)),
            ds.name,
            value["schema_id"],
            value["table_id"],
            uid,
        )
    except (QualityInvalid, LakeAppendInvalid, ValueError, TypeError):
        return None


async def _native_binding(
    tx: Tx, ds: DatasetSpec, physical: object, origin: str, pin: int
) -> NativeQualityBinding | None:
    target = _native_target(ds, physical)
    if target is None or origin != "sync":
        return None
    # The current successful source run must point to the actual target and
    # last native snapshot. No legacy/missing metadata becomes new evidence.
    # NOWAIT avoids sleeping while holding the existing dataset/rule/job locks.
    rows = await tx.fetch(
        """SELECT s.id AS sync_id,s.last_run_id,s.mode,s.updated_at,
                  r.mode AS run_mode,r.status,r.snapshot_ids,r.finished_at
             FROM df.syncs s JOIN df.sync_runs r
               ON r.tenant_id=s.tenant_id AND r.sync_id=s.id AND r.id=s.last_run_id
            WHERE s.tenant_id=$1 AND s.target_dataset_id=$2 AND s.target_name=$3
            LIMIT 2 FOR SHARE OF s,r NOWAIT""",
        ds.tenant_id,
        ds.id,
        ds.name,
    )
    if len(rows) != 1:
        return None
    row = rows[0]
    pins = row["snapshot_ids"]
    if (
        row["status"] != "succeeded"
        or row["mode"] not in {"full", "incremental", "merge"}
        or row["mode"] != row["run_mode"]
        or not isinstance(row["finished_at"], datetime)
        or not isinstance(row["sync_id"], UUID)
        or not isinstance(row["last_run_id"], UUID)
        or type(pins) is not list
        or not 1 <= len(pins) <= 10_000
        or any(type(p) is not int or p <= 0 for p in pins)
        or any(left >= right for left, right in zip(pins, pins[1:], strict=False))
        or pins[-1] != pin
    ):
        return None
    return NativeQualityBinding(
        target,
        UUID(str(row["sync_id"])),
        UUID(str(row["last_run_id"])),
        row["mode"],
        row["updated_at"],
        row["finished_at"],
    )


async def _prepare(tx: Tx, job: queue.Job) -> PreparedQuality:
    # The job, not a request body or a caller-supplied identity, chooses the
    # current rule. Tenant row SHARE precedes dataset/rule/job locks.
    if job.kind != "quality_check" or job.target_id is None or job.exhausted:
        raise QualityInvalid()
    tenant = await tx.fetchrow(
        "SELECT lake_enabled,status FROM df.tenants WHERE id=$1 FOR SHARE", job.tenant_id
    )
    if tenant is None or tenant["status"] != "active" or tenant["lake_enabled"] is not True:
        raise QualityInvalid()
    initial = await tx.fetchrow(
        "SELECT dataset_id,owner_id FROM df.quality_rules WHERE tenant_id=$1 AND id=$2",
        job.tenant_id,
        job.target_id,
    )
    if initial is None:
        raise QualityInvalid()
    dataset_id, owner_id = initial["dataset_id"], initial["owner_id"]
    try:
        snapshot = await load_snapshot_tx(
            tx, job.tenant_id, owner_id, "web", dataset_ids=frozenset({dataset_id})
        )
    except PolicyError:
        raise QualityInvalid() from None
    principal = snapshot.principal
    ds = next((d for d in snapshot.datasets if d.id == dataset_id), None)
    if ds is None:
        raise QualityInvalid()
    data = await tx.fetchrow(
        """SELECT space,name,kind,storage,origin,physical::text,updated_at,
                  last_snapshot_id,required_filters,schema_drift,upstream_deleted
             FROM df.datasets WHERE tenant_id=$1 AND id=$2 FOR UPDATE""",
        job.tenant_id,
        dataset_id,
    )
    rule = await tx.fetchrow(
        """SELECT dataset_id,owner_id,type,params::text,threshold::text,
                   run_on,severity,enabled,updated_at,system_origin
             FROM df.quality_rules WHERE tenant_id=$1 AND id=$2 FOR UPDATE""",
        job.tenant_id,
        job.target_id,
    )
    actual = await tx.fetchrow(
        """SELECT payload::text,started_at,requested_by,clock_timestamp() AS now
             FROM df.df_jobs WHERE tenant_id=$1 AND id=$2 AND kind='quality_check'
               AND target_id=$3 AND status='running' AND attempts=$4
               AND locked_by=$5 AND locked_until>=clock_timestamp() FOR UPDATE""",
        job.tenant_id,
        job.id,
        job.target_id,
        job.attempts,
        job.locked_by,
    )
    if (
        data is None
        or rule is None
        or actual is None
        or actual["requested_by"] != owner_id
        or not isinstance(actual["started_at"], datetime)
        or rule["enabled"] is not True
        or rule["dataset_id"] != dataset_id
        or rule["owner_id"] != owner_id
        or rule["system_origin"] != ""
        or rule["run_on"] != "manual"
        or data["kind"] != "lake"
        or data["storage"] != "ducklake"
        or data["space"] != ds.space
        or data["name"] != ds.name
        or data["schema_drift"] is not None
        or data["upstream_deleted"]
        or type(data["last_snapshot_id"]) is not int
        or data["last_snapshot_id"] <= 0
    ):
        raise QualityInvalid()
    pin = data["last_snapshot_id"]
    # Future native execution must validate the physical identity and read the
    # same pinned version. This payload admits only explicit manual current-run
    # jobs; no historical jobs or after-write claims can be silently rebound.
    expected_payload = {
        "rule_id": str(job.target_id),
        "dataset_id": str(dataset_id),
        "snapshot_id": pin,
        "rule_updated_at": rule["updated_at"].isoformat(),
        "dataset_updated_at": data["updated_at"].isoformat(),
        "policy_version": principal.policy_version,
        "org_authz_version": principal.authz_version,
    }
    for supplied in (dict(job.payload), _document(actual["payload"])):
        if supplied != expected_payload or any(
            type(supplied[key]) is not type(expected) for key, expected in expected_payload.items()
        ):
            raise QualityInvalid()
    grants = await tx.fetch("SELECT role_key,features FROM df.feature_grants")
    roles = principal.roles | {principal.account_role}
    features = expand_features(
        principal.account_role,
        (f for r in grants if r["role_key"] in roles for f in r["features"]),
        (f for r in grants for f in r["features"]),
    )
    params = _document(rule["params"])
    threshold = _document(rule["threshold"])
    parsed_threshold = parse_threshold(threshold)
    native = await _native_binding(tx, ds, data["physical"], data["origin"], pin)
    # Logical query compilation only. This temp relation would be installed by
    # a separately proved native adapter; no arbitrary physical name is used.
    plan = compile_quality(
        cast(RuleKind, rule["type"]),
        params,
        entry=CatalogEntry(
            ds, ("temp", "main", f"snap_{ds.id.hex}"), tuple(data["required_filters"])
        ),
        owner=principal,
        features=features,
        grants=snapshot.grants,
        now=actual["now"],
        run_on="manual",
    )
    digest = hashlib.sha256(
        json.dumps(
            [
                expected_payload,
                str(owner_id),
                rule["type"],
                params,
                threshold,
                rule["severity"],
                data["physical"],
                data["origin"],
                None
                if native is None
                else [
                    str(native.sync_id),
                    str(native.run_id),
                    native.mode,
                    native.sync_updated_at.isoformat(),
                    native.run_finished_at.isoformat(),
                ],
            ],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode()
    ).hexdigest()
    return PreparedQuality(
        QualityBinding(
            job.tenant_id,
            job.target_id,
            dataset_id,
            job.id,
            owner_id,
            rule["updated_at"],
            data["updated_at"],
            principal.policy_version,
            principal.authz_version,
            pin,
            job.attempts,
            actual["started_at"],
            digest,
        ),
        plan,
        ds,
        parsed_threshold,
        native,
    )


async def prepare_quality(db: Database, job: queue.Job) -> PreparedQuality:
    """A short metadata transaction; no native read, job completion or state change."""
    async with db.in_tenant(job.tenant_id) as tx:
        return await _prepare(tx, job)


async def record_unavailable(db: Database, job: queue.Job, prepared: PreparedQuality) -> UUID:
    """Record only a genuine unavailable execution attempt; atomically finish job.

    Not an executor callback: no handler is registered until actual tier-two
    native identity and snapshot execution exist. A future terminal integration
    must use this same transaction, not report success independently.
    """
    async with db.in_tenant(job.tenant_id) as tx:
        current = await _prepare(tx, job)
        if current.binding != prepared.binding:
            raise QualityInvalid()
        b = current.binding
        result: UUID = await tx.fetchval(
            """INSERT INTO df.quality_results(
                 tenant_id,rule_id,dataset_id,snapshot_id,status,duration_ms,job_id,
                 started_at,finished_at,error_code,binding_version,rule_updated_at,
                 dataset_updated_at,policy_version,org_authz_version,job_attempt,
                 binding_sha256,bound_dataset_id)
               VALUES($1,$2,$3,$4,'error',
                      least(2147483647, greatest(0,
                          extract(epoch FROM clock_timestamp()-$5)*1000))::int,
                      $6,$5,clock_timestamp(),'quality_source_unavailable',1,$7,$8,$9,$10,$11,$12,$3)
               RETURNING id""",
            b.tenant_id,
            b.rule_id,
            b.dataset_id,
            b.snapshot_id,
            b.started_at,
            b.job_id,
            b.rule_updated_at,
            b.dataset_updated_at,
            b.policy_version,
            b.org_authz_version,
            b.job_attempt,
            b.digest,
        )
        if not await queue.finish(tx, job, "failed", error="quality_source_unavailable"):
            raise QualityInvalid()
        # No status or downstream release: this boundary has not executed a
        # native snapshot. The existing quality_status is not current evidence.
        return result
