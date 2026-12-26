"""Durable catalog worker: local rules raise sensitivity; review metadata separately."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID

from datafoundation.audit.oplog import Actor, record
from datafoundation.connect.service import _active
from datafoundation.jobs.errors import JobNotNeeded, LeaseLost
from datafoundation.jobs.queue import enqueue
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.policy.decision import (
    ColumnRule,
    DatasetSpec,
    Decision,
    PolicyError,
    decide,
    decide_resource,
)
from datafoundation.policy.repository import Snapshot, load_snapshot_tx
from datafoundation.store import Database, Row, Tx
from datafoundation.tenancy.features import expand_features
from datafoundation.tenancy.principal import Principal

from .catalog_rules import Column, classify, merge_catalog
from .context import DataBlock, assemble, scrub_text
from .errors import AiError
from .gateway import Caller, Gateway

_EXPLICIT_SECRET = re.compile(
    r"(?i)(?:token|secret|authorization|pwd|salt|api[_-]?key)\s*[:=]\s*[^\s,;<>]+"
)


def _clean(value: str) -> str:
    return _EXPLICIT_SECRET.sub("[凭证已移除]", scrub_text(value))


_RANK = {"public": 0, "internal": 1, "masked": 2, "secret": 3}
_SEMANTICS = (
    "money",
    "quantity",
    "percent",
    "duration",
    "time",
    "level",
    "category",
    "person",
    "org",
    "place",
    "code",
    "name",
    "phone",
    "email",
    "id_card",
    "bank",
    "text",
    "file",
)
CATALOG_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["dataset", "columns"],
    "properties": {
        "dataset": {"type": "string", "maxLength": 200},
        "label": {"type": "string", "maxLength": 30},
        "description": {"type": "string", "maxLength": 200},
        "row_meaning": {"type": "string", "maxLength": 60},
        "columns": {
            "type": "array",
            "maxItems": 100,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "label", "semantic_type", "sensitivity"],
                "properties": {
                    "name": {"type": "string", "maxLength": 63},
                    "label": {"type": "string", "maxLength": 30},
                    "description": {"type": "string", "maxLength": 200},
                    "semantic_type": {"type": "string", "enum": list(_SEMANTICS)},
                    "sensitivity": {"type": "string", "enum": list(_RANK)},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "evidence": {"type": "string", "maxLength": 100},
                },
            },
        },
    },
}


@dataclass(frozen=True)
class Meta:
    dataset: Row
    columns: tuple[Row, ...]
    snapshot: Snapshot
    ds: DatasetSpec
    decision: Decision
    features: frozenset[str]

    @property
    def stamp(self) -> tuple[object, ...]:
        p = self.snapshot.principal
        return (
            p.authz_version,
            p.policy_version,
            self.dataset["updated_at"],
            self.dataset["physical"],
            tuple((c["id"], c["updated_at"], c["engine_type"]) for c in self.columns),
        )


async def _features(tx: Tx, snapshot: Snapshot) -> frozenset[str]:
    p = snapshot.principal
    rows = await tx.fetch("SELECT role_key,features FROM df.feature_grants")
    roles = p.roles | {p.account_role}
    return expand_features(
        p.account_role,
        (f for r in rows if r["role_key"] in roles for f in r["features"]),
        (f for r in rows for f in r["features"]),
    )


async def _meta(tx: Tx, tenant: UUID, user: UUID, dataset: UUID, *, approve: bool = False) -> Meta:
    try:
        snapshot = await load_snapshot_tx(tx, tenant, user, "web")
        ds = next((d for d in snapshot.datasets if d.id == dataset), None)
        if ds is None:
            raise AiError("dataset_not_found")
        p = snapshot.principal
        rows = await tx.fetch("SELECT role_key,features FROM df.feature_grants")
        roles = p.roles | {p.account_role}
        features = expand_features(
            p.account_role,
            (f for r in rows if r["role_key"] in roles for f in r["features"]),
            (f for r in rows for f in r["features"]),
        )
        now = await tx.fetchval("SELECT clock_timestamp()")
        decision = decide(p, ds, "manage", snapshot.grants, now)
        row = await tx.fetchrow(
            """SELECT id,space,name,source_id,label,description,row_meaning,
                updated_at,physical::text FROM df.datasets WHERE id=$1""",
            dataset,
        )
        if row is None:
            raise AiError("dataset_not_found")
        source_allowed = (
            row["source_id"] is not None
            and "df.source.manage" in features
            and decide_resource(p, "source", str(row["source_id"]), "manage", snapshot.grants, now)
        )
        allowed = (
            ("df.dataset.manage" in features and decision.allowed)
            if approve
            else (decision.allowed or source_allowed)
        )
        if not allowed:
            raise AiError("dataset_not_found")
        columns = await tx.fetch(
            """SELECT id,name,label,description,logical_type,engine_type,semantic_type,
             sensitivity,sensitivity_auto_raised,suspected_credential,updated_at,source_column
             FROM df.dataset_columns WHERE dataset_id=$1 AND removed_at IS NULL AND NOT is_system
             ORDER BY ordinal,id LIMIT 501""",
            dataset,
        )
        if len(columns) > 500:
            raise AiError("ai_context_too_large")
        return Meta(row, tuple(columns), snapshot, ds, decision, features)
    except PolicyError:
        raise AiError("permission_denied") from None


def _identity(meta: Meta, column: Row | None, value: Any) -> dict[str, Any]:
    return {
        "value": value,
        "column_id": str(column["id"]) if column else None,
        "engine_type": column["engine_type"] if column else None,
        "source_column": column["source_column"] if column else None,
        "binding_sha256": hashlib.sha256(str(meta.dataset["physical"]).encode()).hexdigest(),
    }


async def _lease(tx: Tx, ctx: JobContext) -> UUID:
    ctx.ensure_lease()
    row = await tx.fetchrow(
        """SELECT requested_by FROM df.df_jobs WHERE id=$1 AND tenant_id=$2
       AND status='running' AND attempts=$3 AND locked_by=$4
       AND locked_until>clock_timestamp() FOR UPDATE""",
        ctx.job.id,
        ctx.job.tenant_id,
        ctx.job.attempts,
        ctx.job.locked_by,
    )
    if row is None:
        raise LeaseLost(str(ctx.job.id))
    actor = row["requested_by"]
    if not isinstance(actor, UUID):
        raise JobNotNeeded("catalog_actor_unavailable")
    return actor


class CatalogService:
    def __init__(self, db: Database, gateway: Gateway | None = None) -> None:
        self.db, self.gateway = db, gateway

    async def enqueue(self, principal: Principal, name: str, request: UUID) -> UUID:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await _active(tx, principal)
            if "." not in name:
                raise AiError("dataset_not_found")
            space, key = name.split(".", 1)
            dataset = await tx.fetchval(
                "SELECT id FROM df.datasets WHERE space=$1 AND name=$2", space, key
            )
            if not isinstance(dataset, UUID):
                raise AiError("dataset_not_found")
            await _meta(tx, principal.tenant_id, principal.user_id, dataset)
            dedupe = f"ai_catalog:{principal.tenant_id}:{dataset}"
            job = await enqueue(
                tx,
                tenant_id=principal.tenant_id,
                kind="ai_catalog",
                target_id=dataset,
                idempotency_key=f"ai_catalog:{principal.tenant_id}:{request}",
                dedupe_key=dedupe,
                requested_by=principal.user_id,
                payload={"request_id": str(request)},
            )
            if job is None:
                job = await tx.fetchval(
                    "SELECT id FROM df.df_jobs WHERE dedupe_key=$1 AND status='pending'", dedupe
                )
            if not isinstance(job, UUID):
                raise AiError("ai_unavailable")
            return job

    async def run(self, ctx: JobContext) -> dict[str, int]:
        tenant, dataset = ctx.job.tenant_id, ctx.job.target_id
        if dataset is None:
            raise JobNotNeeded("catalog_dataset_unavailable")
        async with ctx.tenant() as tx:
            actor = await _lease(tx, ctx)
            try:
                meta = await _meta(tx, tenant, actor, dataset)
            except AiError:
                raise JobNotNeeded("catalog_permission_changed") from None
            if await tx.fetchval(
                """SELECT EXISTS(SELECT 1 FROM df.audit_log WHERE action='ai.catalog.complete'
                   AND detail->>'job_id'=$1)""",
                str(ctx.job.id),
            ):
                return {"catalogued": 0, "suggestions": 0}
        columns = tuple(
            Column(c["name"], c["engine_type"], c["description"], c["sensitivity"])
            for c in meta.columns
        )
        # Real local name/type rule; no unauthorized sampling or raw row data.
        rules = {c.name: classify(c) for c in columns}
        catalog_name = f"{meta.dataset['space']}.{meta.dataset['name']}"
        merged: list[dict[str, Any]] = []
        labels: dict[str, str] = {}
        descriptions: dict[str, str] = {}
        suspect_refs: set[str] = set()
        model_fields: set[tuple[str | None, str]] = set()
        request = ctx.job.id
        raw_request = ctx.job.payload.get("request_id")
        if isinstance(raw_request, str):
            try:
                request = UUID(raw_request)
            except ValueError:
                raise JobNotNeeded("catalog_request_invalid") from None
        for start in range(0, len(columns), 100):
            batch = columns[start : start + 100]
            model: dict[str, Any] = {}
            real_model = False
            try:
                prompt = assemble(
                    "catalog.describe_table",
                    (
                        DataBlock(
                            "dataset",
                            str(dataset),
                            {
                                "dataset": catalog_name,
                                "label": meta.dataset["label"],
                                "description": meta.dataset["description"],
                                "columns": [c.__dict__ for c in batch],
                            },
                            required=True,
                        ),
                    ),
                )
                suspect_refs.update(prompt.suspect_refs)
                if self.gateway is not None:
                    completion = await self.gateway.complete(
                        Caller(tenant, actor, request, dataset), prompt, CATALOG_SCHEMA
                    )
                    model = completion.output
                    real_model = completion.provider != "fake"
            except AiError as exc:
                if exc.code == "permission_denied":
                    raise JobNotNeeded("catalog_permission_changed") from None
            raw = model.get("columns", [])
            names = {c.name for c in batch}
            if not isinstance(raw, list) or any(
                not isinstance(v, dict)
                or not isinstance(v.get("name"), str)
                or v["name"] not in names
                for v in raw
            ):
                model = {}
            elif len({v["name"] for v in raw}) != len(raw):
                model = {}
            if model.get("dataset") == catalog_name:
                for k in ("label", "description", "row_meaning"):
                    val = model.get(k)
                    if isinstance(val, str):
                        labels[k] = _clean(val)[
                            : {"label": 30, "description": 200, "row_meaning": 60}[k]
                        ]
                        if real_model:
                            model_fields.add((None, k))
            names = {c.name for c in batch}
            raw_columns = model.get("columns", [])
            if model.get("dataset") == catalog_name and isinstance(raw_columns, list):
                for item in raw_columns:
                    if (
                        isinstance(item, dict)
                        and item.get("name") in names
                        and isinstance(item.get("description"), str)
                    ):
                        descriptions[item["name"]] = _clean(item["description"])[:200]
                        if real_model:
                            model_fields.add((item["name"], "description"))
            merged_batch = merge_catalog(catalog_name, batch, rules, model)
            if real_model and isinstance(raw_columns, list):
                by_raw = {
                    v.get("name"): v
                    for v in raw_columns
                    if isinstance(v, dict) and isinstance(v.get("name"), str)
                }
                for item in merged_batch:
                    for field in ("label", "semantic_type"):
                        if item[field] == by_raw.get(item["name"], {}).get(field) and item[
                            field
                        ] != getattr(rules[item["name"]], field):
                            model_fields.add((item["name"], field))
            merged.extend(merged_batch)
            ctx.ensure_lease()
        count = 0
        raised = 0
        async with ctx.tenant() as tx:
            await tx.fetchval("SELECT id FROM df.tenants WHERE id=$1 FOR UPDATE", tenant)
            if await _lease(tx, ctx) != actor:
                raise JobNotNeeded("catalog_permission_changed")
            try:
                final = await _meta(tx, tenant, actor, dataset)
            except AiError:
                raise JobNotNeeded("catalog_permission_changed") from None
            if final.stamp != meta.stamp:
                raise JobNotNeeded("catalog_generation_changed")
            by_name = {c["name"]: c for c in final.columns}
            for candidate in merged:
                old = by_name[candidate["name"]]
                level = "secret" if old["suspected_credential"] else candidate["sensitivity"]
                if _RANK[level] > _RANK[old["sensitivity"]] or (
                    candidate["suspected_credential"] and not old["suspected_credential"]
                ):
                    await tx.execute(
                        """UPDATE df.dataset_columns SET sensitivity=$2,
                           sensitivity_auto_raised=true,
                           suspected_credential=suspected_credential OR $3,
                           updated_at=clock_timestamp() WHERE id=$1""",
                        old["id"],
                        level,
                        candidate["suspected_credential"],
                    )
                    raised += 1
                candidate["description"] = (
                    descriptions.get(candidate["name"])
                    or f"{candidate['label']}，{old['engine_type']}"[:200]
                )
                for f in ("label", "semantic_type", "description"):
                    value = candidate[f]
                    if value != old[f]:
                        count += await self._suggest(
                            tx,
                            tenant,
                            dataset,
                            ctx.job.id,
                            final,
                            old,
                            f,
                            value,
                            old[f],
                            "model" if (old["name"], f) in model_fields else "rule",
                        )
            for f, value in labels.items():
                if value and value != final.dataset[f]:
                    count += await self._suggest(
                        tx,
                        tenant,
                        dataset,
                        ctx.job.id,
                        final,
                        None,
                        f,
                        value,
                        final.dataset[f],
                        "model" if (None, f) in model_fields else "rule",
                    )
            if raised:
                await tx.execute(
                    "UPDATE df.tenants SET policy_version=policy_version+1 WHERE id=$1", tenant
                )
            if suspect_refs and not await tx.fetchval(
                """SELECT EXISTS(SELECT 1 FROM df.audit_log
                WHERE action='ai.injection_suspect' AND request_id=$1)""",
                request,
            ):
                await record(
                    tx,
                    tenant_id=tenant,
                    actor=Actor("member", str(actor)),
                    action="ai.injection_suspect",
                    target_type="ai_task",
                    target_id="catalog.describe_table",
                    request_id=request,
                    detail={"refs": sorted(suspect_refs)},
                )
            await record(
                tx,
                tenant_id=tenant,
                actor=Actor("member", str(actor)),
                action="ai.catalog.complete",
                target_type="dataset",
                target_id=str(dataset),
                detail={"job_id": str(ctx.job.id), "raised": raised, "suggestions": count},
                request_id=request,
            )
        return {"catalogued": len(columns), "suggestions": count, "raised": raised}

    @staticmethod
    async def _suggest(
        tx: Tx,
        tenant: UUID,
        dataset: UUID,
        job: UUID,
        meta: Meta,
        column: Row | None,
        field: str,
        value: Any,
        previous: Any,
        source: str,
    ) -> int:
        name = column["name"] if column else None
        await tx.execute(
            """UPDATE df.ai_suggestions SET status='superseded' WHERE dataset_id=$1
            AND column_name IS NOT DISTINCT FROM $2 AND field=$3 AND status='pending'""",
            dataset,
            name,
            field,
        )
        await tx.execute(
            """INSERT INTO df.ai_suggestions(tenant_id,dataset_id,column_name,field,
            suggested_value,current_value,source,evidence,job_id)
            VALUES($1,$2,$3,$4,$5::jsonb,$6::jsonb,$8,'metadata review required',$7)""",
            tenant,
            dataset,
            name,
            field,
            json.dumps(value),
            json.dumps(_identity(meta, column, previous)),
            job,
            source,
        )
        return 1

    async def decide_suggestion(
        self, principal: Principal, id: UUID, *, accept: bool, value: Any = None
    ) -> dict[str, Any]:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await _active(tx, principal)
            await tx.fetchval(
                "SELECT id FROM df.tenants WHERE id=$1 FOR UPDATE", principal.tenant_id
            )
            row = await tx.fetchrow(
                """SELECT * FROM df.ai_suggestions WHERE id=$1 AND status='pending' FOR UPDATE""",
                id,
            )
            if row is None:
                raise AiError("ai_suggestion_not_found")
            try:
                meta = await _meta(
                    tx, principal.tenant_id, principal.user_id, row["dataset_id"], approve=True
                )
            except AiError:
                raise AiError("ai_suggestion_not_found") from None
            previous = (
                json.loads(row["current_value"])
                if isinstance(row["current_value"], str)
                else row["current_value"]
            )
            if not isinstance(previous, dict):
                raise AiError("ai_suggestion_not_found")
            col = next((c for c in meta.columns if str(c["id"]) == previous.get("column_id")), None)
            field = row["field"]
            current = col[field] if col else meta.dataset.get(field)
            if row["column_name"] is not None and (
                col is None
                or meta.decision.cols.get(col["id"], ColumnRule.HIDDEN) == ColumnRule.HIDDEN
            ):
                raise AiError("ai_suggestion_not_found")
            if previous != _identity(meta, col, current):
                raise AiError("ai_suggestion_not_found")
            if accept:
                suggested = (
                    json.loads(row["suggested_value"])
                    if isinstance(row["suggested_value"], str)
                    else row["suggested_value"]
                )
                await self._apply(
                    tx, principal, meta, col, field, current, suggested if value is None else value
                )
                await tx.execute(
                    "UPDATE df.tenants SET policy_version=policy_version+1 WHERE id=$1",
                    principal.tenant_id,
                )
            state = "accepted" if accept else "rejected"
            await tx.execute(
                "UPDATE df.ai_suggestions SET status=$2,decided_by=$3,decided_at=clock_timestamp() "
                "WHERE id=$1",
                id,
                state,
                principal.user_id,
            )
            await record(
                tx,
                tenant_id=principal.tenant_id,
                actor=Actor("member", str(principal.user_id), principal.name),
                action="ai.suggestion.accept" if accept else "ai.suggestion.reject",
                target_type="ai_suggestion",
                target_id=str(id),
            )
            return _view({**row, "status": state}, meta.dataset)

    @staticmethod
    async def _apply(
        tx: Tx,
        principal: Principal,
        meta: Meta,
        col: Row | None,
        field: str,
        current: Any,
        value: Any,
    ) -> None:
        if not isinstance(value, str) or _clean(value) != value:
            raise AiError("validation_failed")
        if col is None:
            statements = {
                "label": "UPDATE df.datasets SET label=$2, "
                "updated_at=clock_timestamp() WHERE id=$1",
                "description": "UPDATE df.datasets SET description=$2, "
                "updated_at=clock_timestamp() WHERE id=$1",
                "row_meaning": "UPDATE df.datasets SET row_meaning=$2, "
                "updated_at=clock_timestamp() WHERE id=$1",
            }
            maxlen = {"label": 50, "description": 1000, "row_meaning": 60}
            target = meta.dataset["id"]
        else:
            statements = {
                "label": "UPDATE df.dataset_columns SET label=$2, "
                "updated_at=clock_timestamp() WHERE id=$1",
                "description": "UPDATE df.dataset_columns SET description=$2, "
                "updated_at=clock_timestamp() WHERE id=$1",
                "semantic_type": "UPDATE df.dataset_columns SET semantic_type=$2, "
                "updated_at=clock_timestamp() WHERE id=$1",
                "sensitivity": "UPDATE df.dataset_columns SET sensitivity=$2, "
                "updated_at=clock_timestamp() WHERE id=$1",
            }
            maxlen = {"label": 50, "description": 500, "semantic_type": 30, "sensitivity": 10}
            target = col["id"]
            if field == "semantic_type":
                family = col["engine_type"].lower().split("(")[0].strip()
                numeric = family in {
                    "integer",
                    "int",
                    "bigint",
                    "smallint",
                    "tinyint",
                    "hugeint",
                    "float",
                    "double",
                    "double precision",
                    "decimal",
                    "numeric",
                    "real",
                }
                time = family.startswith(("date", "time", "timestamp"))
                incompatible = (
                    value in {"money", "quantity", "percent", "duration", "level"} and not numeric
                ) or (value == "time" and not time)
                if (
                    value not in _SEMANTICS
                    or incompatible
                    or (value in ("id_card", "bank") and col["sensitivity"] != "secret")
                ):
                    raise AiError("validation_failed")
            if field == "sensitivity":
                if value not in _RANK or (
                    col["semantic_type"] in ("id_card", "bank") and value != "secret"
                ):
                    raise AiError("validation_failed")
                if _RANK[value] < _RANK[current]:
                    if col["suspected_credential"]:
                        raise AiError("grant_exceeds_own")
                    now = await tx.fetchval("SELECT clock_timestamp()")
                    own = decide(
                        meta.snapshot.principal, meta.ds, "query", meta.snapshot.grants, now
                    )
                    if (
                        "df.policy.manage" not in meta.features
                        or not principal.has("df.policy.manage")
                        or own.cols.get(col["id"]) != ColumnRule.VISIBLE
                    ):
                        raise AiError("grant_exceeds_own")
        if field not in statements or len(value) > maxlen[field]:
            raise AiError("validation_failed")
        await tx.execute(statements[field], target, value)

    async def list(
        self, principal: Principal, dataset: UUID | None, status: str, limit: int, offset: int
    ) -> tuple[list[dict[str, Any]], int]:
        if (
            status not in ("pending", "accepted", "rejected", "superseded")
            or not 1 <= limit <= 200
            or offset < 0
        ):
            raise AiError("validation_failed")
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await _active(tx, principal)
            snapshot = await load_snapshot_tx(tx, principal.tenant_id, principal.user_id, "web")
            features = await _features(tx, snapshot)
            if "df.dataset.manage" not in features:
                return [], 0
            now = await tx.fetchval("SELECT clock_timestamp()")
            decisions = {}
            for ds in snapshot.datasets:
                if dataset is not None and ds.id != dataset:
                    continue
                decision = decide(snapshot.principal, ds, "manage", snapshot.grants, now)
                if decision.allowed:
                    decisions[ds.id] = decision
            ids = list(decisions)
            rows = await tx.fetch(
                """SELECT * FROM df.ai_suggestions WHERE dataset_id=ANY($1::uuid[])
                AND status=$2 ORDER BY created_at DESC,id LIMIT 5001""",
                ids,
                status,
            )
            if len(rows) > 5000:
                raise AiError("ai_context_too_large")
            wanted = list({r["dataset_id"] for r in rows})
            datasets = await tx.fetch(
                """SELECT id,space,name,physical::text FROM df.datasets
                WHERE id=ANY($1::uuid[])""",
                wanted,
            )
            by_id = {d["id"]: d for d in datasets}
            columns = await tx.fetch(
                """SELECT id,dataset_id,name,engine_type,source_column
                 FROM df.dataset_columns WHERE dataset_id=ANY($1::uuid[])
                 AND removed_at IS NULL AND NOT is_system""",
                wanted,
            )
            by_col = {str(c["id"]): c for c in columns}
            result = []
            for row in rows:
                data = by_id.get(row["dataset_id"])
                value = (
                    json.loads(row["current_value"])
                    if isinstance(row["current_value"], str)
                    else row["current_value"]
                )
                if data is None or not isinstance(value, dict):
                    continue
                cid = value.get("column_id")
                col = by_col.get(cid) if isinstance(cid, str) else None
                if row["column_name"] is not None and (
                    col is None
                    or col["dataset_id"] != data["id"]
                    or col["name"] != row["column_name"]
                    or decisions[data["id"]].cols.get(col["id"], ColumnRule.HIDDEN)
                    == ColumnRule.HIDDEN
                ):
                    continue
                # Compare identity only; acceptance still checks original value
                # under its own short authorized transaction.
                identity = {
                    "value": value.get("value"),
                    "column_id": str(col["id"]) if col else None,
                    "engine_type": col["engine_type"] if col else None,
                    "source_column": col["source_column"] if col else None,
                    "binding_sha256": hashlib.sha256(str(data["physical"]).encode()).hexdigest(),
                }
                if identity != value:
                    continue
                result.append(_view(row, data))
            return result[offset : offset + limit], len(result)


def _view(row: Row, dataset: Row) -> dict[str, Any]:
    value = (
        json.loads(row["current_value"])
        if isinstance(row["current_value"], str)
        else row["current_value"]
    )
    return {
        "id": row["id"],
        "dataset": {"id": dataset["id"], "name": f"{dataset['space']}.{dataset['name']}"},
        "column_name": row["column_name"],
        "field": row["field"],
        "suggested_value": json.loads(row["suggested_value"])
        if isinstance(row["suggested_value"], str)
        else row["suggested_value"],
        "current_value": value.get("value") if isinstance(value, dict) else value,
        **{k: row[k] for k in ("source", "confidence", "evidence", "status", "created_at")},
    }


def register_catalog(registry: Registry, gateway: Gateway | None = None) -> None:
    async def handler(ctx: JobContext) -> dict[str, int]:
        return await CatalogService(ctx.db, gateway).run(ctx)

    registry.register("ai_catalog", handler, timeout=timedelta(minutes=5))
