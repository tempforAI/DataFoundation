"""Scoped current quality read and registration authorization, not registered.

Phase two's actual activated lake witness and worker readiness are not available
yet. Never infer them from a catalog's active label, reserved proof, journal
ready state, or a historical quality row. Read metadata may be displayed only
after real current discover authorization. Detail values require full source
row rights and every referenced column's current unmasked visibility.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import cast
from uuid import UUID

from datafoundation.config import Role, Settings
from datafoundation.connect.catalog_read import _current_features
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.service import _active
from datafoundation.gateway.rewrite import CatalogEntry
from datafoundation.pipeline.quality_binding import _native_binding
from datafoundation.pipeline.quality_plan import _template, compile_quality
from datafoundation.pipeline.quality_read_models import (
    QualityResultMetadata,
    QualityResultPage,
    QualityRuleInput,
    QualityRuleMetadata,
    QualityRulePage,
)
from datafoundation.pipeline.quality_result import QualityInvalid, RuleKind, parse_threshold
from datafoundation.policy.decision import DatasetSpec, PolicyError, decide
from datafoundation.policy.model_guard import authorize_model_inputs
from datafoundation.policy.repository import Snapshot, load_snapshot_tx
from datafoundation.store import Database, Row, Tx
from datafoundation.tenancy.principal import Principal

_RULE_COLUMNS = """id,dataset_id,name,type,severity,run_on,enabled,owner_id,system_origin,
                  created_at,updated_at,description,params::text,threshold::text,schedule::text"""
_MAX_PAGE = 100
_MAX_OFFSET = 10_000


def _object(raw: object) -> dict[str, object]:
    try:
        doc = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        raise QualityInvalid() from None
    if not isinstance(doc, dict) or not all(isinstance(k, str) for k in doc):
        raise QualityInvalid()
    return dict(doc)


def _page(limit: int, offset: int) -> None:
    if type(limit) is not int or type(offset) is not int or not 1 <= limit <= _MAX_PAGE:
        raise QualityInvalid()
    if not 0 <= offset <= _MAX_OFFSET:
        raise QualityInvalid()


async def _discover(
    tx: Tx, actor: Principal, dataset: UUID
) -> tuple[Snapshot, DatasetSpec, datetime]:
    try:
        snap = await load_snapshot_tx(
            tx, actor.tenant_id, actor.user_id, "web", dataset_ids=frozenset({dataset})
        )
        ds = next((d for d in snap.datasets if d.id == dataset), None)
        now: datetime = await tx.fetchval("SELECT clock_timestamp()")
        if ds is None or not decide(snap.principal, ds, "discover", snap.grants, now).discoverable:
            raise SourceConflict("quality_rule_not_found")
        return snap, ds, now
    except PolicyError:
        raise SourceConflict("quality_rule_not_found") from None


def _safe_schedule(run_on: str, raw: object) -> dict[str, object] | None:
    if run_on != "cron":
        if raw is not None:
            raise QualityInvalid()
        return None
    doc = _object(raw)
    if (
        set(doc) != {"type", "cron", "timezone"}
        or doc["type"] != "cron"
        or not isinstance(doc["cron"], str)
        or not 1 <= len(doc["cron"]) <= 100
        or not isinstance(doc["timezone"], str)
        or not 1 <= len(doc["timezone"]) <= 128
        or any(ord(c) < 32 for c in doc["cron"] + doc["timezone"])
    ):
        raise QualityInvalid()
    return doc


def _detail(
    row: Row, snap: Snapshot, ds: DatasetSpec, now: datetime
) -> tuple[dict[str, object], dict[str, object], dict[str, object] | None] | None:
    try:
        authorize_model_inputs(snap.principal, {ds.id: ds}, {ds.id: frozenset()}, snap.grants, now)
        params, threshold = _object(row["params"]), _object(row["threshold"])
        parse_threshold(threshold)
        # Share the exact existing fixed rule template's parameter and column
        # validation. Custom SQL/freshness/unknown historical rules are never
        # parsed or returned as if their referenced columns were known.
        _tree, refs = _template(
            cast(RuleKind, row["type"]),
            params,
            CatalogEntry(ds, ("temp", "main", f"snap_{ds.id.hex}")),
        )
        authorize_model_inputs(
            snap.principal, {ds.id: ds}, {ds.id: frozenset(c.id for c in refs)}, snap.grants, now
        )
        return params, threshold, _safe_schedule(row["run_on"], row["schedule"])
    except (QualityInvalid, PolicyError, ValueError, TypeError):
        return None


def _project(row: Row, snap: Snapshot, ds: DatasetSpec, now: datetime) -> QualityRuleMetadata:
    details = _detail(row, snap, ds, now)
    return QualityRuleMetadata(
        id=row["id"],
        dataset_id=ds.id,
        name=row["name"],
        type=row["type"],
        severity=row["severity"],
        run_on=row["run_on"],
        enabled=row["enabled"],
        owner_id=row["owner_id"],
        system_origin=row["system_origin"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        details_redacted=details is None,
        description=None if details is None else row["description"],
        params=None if details is None else details[0],
        threshold=None if details is None else details[1],
        schedule=None if details is None else details[2],
    )


class QualityRead:
    """Only independently bounded, dataset-scoped metadata. No public routing."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def rule(self, actor: Principal, id_: UUID) -> QualityRuleMetadata:
        async with self.db.in_tenant(actor.tenant_id, isolation="repeatable_read") as tx:
            await _active(tx, actor)
            target = await tx.fetchrow(
                "SELECT dataset_id FROM df.quality_rules WHERE tenant_id=$1 AND id=$2",
                actor.tenant_id,
                id_,
            )
            if target is None:
                raise SourceConflict("quality_rule_not_found")
            snap, ds, now = await _discover(tx, actor, target["dataset_id"])
            row = await tx.fetchrow(
                f"SELECT {_RULE_COLUMNS} FROM df.quality_rules WHERE tenant_id=$1 AND id=$2",  # noqa: S608
                actor.tenant_id,
                id_,
            )
            if row is None:
                raise SourceConflict("quality_rule_not_found")
            return _project(row, snap, ds, now)

    async def rules(
        self, actor: Principal, dataset: UUID, *, limit: int = 50, offset: int = 0
    ) -> QualityRulePage:
        _page(limit, offset)
        async with self.db.in_tenant(actor.tenant_id, isolation="repeatable_read") as tx:
            await _active(tx, actor)
            snap, ds, now = await _discover(tx, actor, dataset)
            total: int = await tx.fetchval(
                "SELECT count(*) FROM df.quality_rules WHERE tenant_id=$1 AND dataset_id=$2",
                actor.tenant_id,
                dataset,
            )
            rows = await tx.fetch(
                f"""SELECT {_RULE_COLUMNS} FROM df.quality_rules
                      WHERE tenant_id=$1 AND dataset_id=$2
                      ORDER BY updated_at DESC,id LIMIT $3 OFFSET $4""",  # noqa: S608
                actor.tenant_id,
                dataset,
                limit,
                offset,
            )
            return QualityRulePage(
                items=[_project(row, snap, ds, now) for row in rows], total=total
            )

    async def results(
        self, actor: Principal, dataset: UUID, *, limit: int = 50, offset: int = 0
    ) -> QualityResultPage:
        _page(limit, offset)
        async with self.db.in_tenant(actor.tenant_id, isolation="repeatable_read") as tx:
            await _active(tx, actor)
            await _discover(tx, actor, dataset)
            # Legacy rows had only a rule FK, not a matching dataset FK.
            # Exclude mismatched legacy rows entirely and select only safe
            # metadata. No internal proof field, status, count, or samples.
            total: int = await tx.fetchval(
                """SELECT count(*) FROM df.quality_results q JOIN df.quality_rules r
                     ON r.tenant_id=q.tenant_id AND r.id=q.rule_id AND r.dataset_id=q.dataset_id
                    WHERE q.tenant_id=$1 AND q.dataset_id=$2""",
                actor.tenant_id,
                dataset,
            )
            rows = await tx.fetch(
                """SELECT q.id,q.rule_id,q.dataset_id,q.started_at,q.finished_at
                     FROM df.quality_results q JOIN df.quality_rules r
                       ON r.tenant_id=q.tenant_id AND r.id=q.rule_id AND r.dataset_id=q.dataset_id
                    WHERE q.tenant_id=$1 AND q.dataset_id=$2
                    ORDER BY q.finished_at DESC,q.id LIMIT $3 OFFSET $4""",
                actor.tenant_id,
                dataset,
                limit,
                offset,
            )
            return QualityResultPage(
                items=[QualityResultMetadata.model_validate(dict(row)) for row in rows], total=total
            )


async def require_quality_registration(
    db: Database, settings: Settings, actor: Principal, request: QualityRuleInput
) -> None:
    """Real authorization and eligibility before future mutation; currently closed.

    No activation function or worker registry exists. Even all row-level
    metadata being current cannot return success until separately proved
    deployment activation and registered worker availability are available.
    """
    async with db.in_tenant(actor.tenant_id) as tx:
        await _active(tx, actor)
        snap, ds, now = await _discover(tx, actor, request.dataset_id)
        features = await _current_features(tx, snap, actor)
        if (
            "df.pipeline.manage" not in features
            or not decide(snap.principal, ds, "manage", snap.grants, now).allowed
            or request.owner_id not in (None, actor.user_id)
        ):
            raise SourceConflict("permission_denied")
        if request.run_on != "manual" or request.schedule is not None:
            raise QualityInvalid()
        parse_threshold(request.threshold)
        if settings.role is not Role.SERVER or settings.tier != 2:
            raise SourceConflict("lake_not_enabled")
        row = await tx.fetchrow(
            """SELECT d.kind,d.storage,d.origin,d.space,d.name,d.physical::text,
                      d.last_snapshot_id,d.required_filters,d.schema_drift,d.upstream_deleted,
                      t.lake_enabled,c.status AS catalog_status
                 FROM df.datasets d JOIN df.tenants t ON t.id=d.tenant_id
                 LEFT JOIN df.tenant_lake_catalogs c ON c.tenant_id=d.tenant_id
                WHERE d.tenant_id=$1 AND d.id=$2 FOR SHARE OF d""",
            actor.tenant_id,
            ds.id,
        )
        if (
            row is None
            or row["lake_enabled"] is not True
            or row["catalog_status"] != "active"
            or row["kind"] != "lake"
            or row["storage"] != "ducklake"
            or row["space"] != ds.space
            or row["name"] != ds.name
            or row["schema_drift"] is not None
            or row["upstream_deleted"]
            or type(row["last_snapshot_id"]) is not int
            or row["last_snapshot_id"] <= 0
        ):
            raise SourceConflict("lake_not_enabled")
        compile_quality(
            request.type,
            request.params,
            entry=CatalogEntry(
                ds, ("temp", "main", f"snap_{ds.id.hex}"), tuple(row["required_filters"])
            ),
            owner=snap.principal,
            features=features,
            grants=snap.grants,
            now=now,
            run_on="manual",
        )
        if (
            await _native_binding(tx, ds, row["physical"], row["origin"], row["last_snapshot_id"])
            is None
        ):
            raise SourceConflict("lake_not_enabled")
        # 0020 explicitly says ready/legacy active not deployment activation.
        # Do not replace this retained gate with a heartbeat regex or a test
        # fixture. A real owner-only activation proof and live worker capability
        # must be added and verified before this service is exposed.
        raise SourceConflict("lake_not_enabled")
