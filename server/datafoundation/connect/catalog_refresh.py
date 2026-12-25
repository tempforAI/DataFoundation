"""Explicit direct PostgreSQL metadata refresh, with stable/retired column identity."""

from __future__ import annotations

import json
from uuid import UUID, uuid4

from pydantic import Field, StrictInt
from sqlglot import exp

from datafoundation.ai.catalog_rules import Column, Rule, classify
from datafoundation.ai.context import scrub_text
from datafoundation.audit.oplog import Actor, record
from datafoundation.connect.catalog_mutations import RegisteredVersion
from datafoundation.connect.catalog_read import CatalogRead, DatasetDetail, _current_features
from datafoundation.connect.catalog_registration import _key, _unique
from datafoundation.connect.direct_generation import (
    binding_identity,
    invalid_originals,
    original_discovery,
)
from datafoundation.connect.direct_types import engine_type as _engine
from datafoundation.connect.native_identity import parse_bound
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.service import _active
from datafoundation.policy.decision import DatasetSpec, decide, decide_resource
from datafoundation.policy.repository import Snapshot, load_snapshot_tx
from datafoundation.store import Database, Row, Tx
from datafoundation.tenancy.principal import Principal

_RANK = {"public": 0, "internal": 1, "masked": 2, "secret": 3}


class DirectRefreshBody(RegisteredVersion):
    source_config_version: StrictInt = Field(ge=1)
    # Raw identifiers are chosen by an explicit tenant-owner confirmation,
    # never inferred as a request to reveal previously excluded columns.
    confirm_new_columns: list[str] = Field(default_factory=list, max_length=1000)


class DirectRefreshOut(DatasetDetail):
    refresh_pending: bool
    reviewable_new_columns: list[str] = Field(default_factory=list)


def _higher(old: str, new: str) -> str:
    return max(
        ("masked", old if old in _RANK else "secret", new if new in _RANK else "secret"),
        key=_RANK.__getitem__,
    )


def _raw(row: Row) -> str:
    value = row["source_column"] or row["name"]
    if not isinstance(value, str) or not value:
        raise SourceConflict("source_state_invalid")
    return value


def _hard_new(row: Row) -> bool:
    raw = row["name"]
    engine = _engine(row["logical_type"], row["native_type"])
    return (
        raw.casefold().startswith("_df_")
        or engine is None
        or scrub_text(raw) != raw
        or classify(Column(raw, engine)).sensitivity == "secret"
    )


async def _new_column(
    tx: Tx,
    tenant: UUID,
    dataset: UUID,
    name: str,
    ordinal: int,
    row: Row,
    rule: Rule,
    *,
    old: Row | None = None,
    tombstone: bool = False,
) -> UUID:
    id = uuid4()
    engine = _engine(row["logical_type"], row["native_type"]) or "UNKNOWN"
    sensitivity = (
        "secret"
        if tombstone
        else _higher(old["sensitivity"] if old is not None else "masked", rule.sensitivity)
    )
    if tombstone:
        name = f"_df_excluded_{id.hex}"
    suspected = rule.suspected_credential or (old is not None and old["suspected_credential"])
    # A hard-secret semantic classification remains hard-secret after a
    # physical type change; its old UUID stays retired, never retargeted.
    semantic = (
        old["semantic_type"]
        if old is not None and old["semantic_type"] in ("id_card", "bank")
        else rule.semantic_type
    )
    if semantic in ("id_card", "bank") or suspected:
        sensitivity = "secret"
    await tx.execute(
        """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,source_column,
        logical_type,engine_type,nullable,semantic_type,sensitivity,label,sensitivity_pending,
        sensitivity_auto_raised,suspected_credential,is_system,removed_at)
        VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,true,$13,$14,$15,
            CASE WHEN $15 THEN clock_timestamp() ELSE NULL END)""",
        id,
        tenant,
        dataset,
        ordinal,
        name,
        row["name"],
        row["logical_type"],
        engine,
        row["nullable"],
        semantic,
        sensitivity,
        rule.label,
        sensitivity in ("masked", "secret"),
        suspected,
        tombstone,
    )
    return id


class CatalogRefresh:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def _context(
        self, tx: Tx, p: Principal, id: UUID, body: DirectRefreshBody
    ) -> tuple[Snapshot, DatasetSpec, Row, Row, Row, Row]:
        await _active(tx, p)
        await tx.fetchval("SELECT id FROM df.tenants WHERE id=$1 FOR UPDATE", p.tenant_id)
        snapshot = await load_snapshot_tx(tx, p.tenant_id, p.user_id, "web")
        features = await _current_features(tx, snapshot, p)
        if "df.dataset.manage" not in features:
            raise SourceConflict("permission_denied")
        ds = next((d for d in snapshot.datasets if d.id == id), None)
        if ds is None or ds.kind != "federated":
            raise SourceConflict("dataset_not_found")
        now = await tx.fetchval("SELECT clock_timestamp()")
        discover = decide(snapshot.principal, ds, "discover", snapshot.grants, now)
        manage = decide(snapshot.principal, ds, "manage", snapshot.grants, now)
        if not discover.discoverable:
            raise SourceConflict("dataset_not_found")
        if not manage.allowed:
            raise SourceConflict("permission_denied")
        dataset = await tx.fetchrow(
            "SELECT *,physical::text FROM df.datasets WHERE id=$1 FOR UPDATE", id
        )
        if dataset is None:
            raise SourceConflict("dataset_not_found")
        if (
            dataset["updated_at"] != body.if_updated_at
            or snapshot.principal.policy_version != body.policy_version
        ):
            raise SourceConflict("version_conflict")
        if dataset["origin"] != "table" or dataset["upstream_deleted"]:
            raise SourceConflict("source_state_invalid")
        physical = json.loads(dataset["physical"])
        # A historical unbound dataset or a different configuration can never
        # inherit its old grants into a same-shaped replacement database.
        bound = binding_identity(physical, body.source_config_version)
        original = original_discovery(physical, body.source_config_version)
        if bound is None or original is None:
            raise SourceConflict("source_state_invalid")
        if await invalid_originals(
            tx, p.tenant_id, dataset["source_id"], body.source_config_version, {original}
        ):
            raise SourceConflict("source_state_invalid")
        source = await tx.fetchrow(
            """SELECT id,type,lifecycle,config_version,connectivity_status,
            connectivity_config_version,
            discovery_status FROM df.sources WHERE id=$1 FOR UPDATE""",
            dataset["source_id"],
        )
        if (
            source is None
            or source["type"] != "postgresql"
            or source["lifecycle"] != "enabled"
            or source["config_version"] != body.source_config_version
            or source["connectivity_config_version"] != body.source_config_version
            or source["connectivity_status"] != "ok"
            or source["discovery_status"] != "succeeded"
        ):
            raise SourceConflict("source_state_invalid")
        discovery = await tx.fetchrow(
            """SELECT id,status,config_version,truncated FROM df.source_discoveries
            WHERE source_id=$1 ORDER BY seq DESC LIMIT 1 FOR SHARE""",
            source["id"],
        )
        if (
            discovery is None
            or discovery["status"] != "succeeded"
            or discovery["truncated"]
            or discovery["config_version"] != body.source_config_version
        ):
            raise SourceConflict("source_state_invalid")
        obj = await tx.fetchrow(
            """SELECT id,object_kind,hidden,primary_key,row_estimate,native_identity::text
            FROM df.source_objects
            WHERE discovery_id=$1 AND schema_name=$2 AND object_name=$3 FOR SHARE""",
            discovery["id"],
            physical["schema"],
            physical["table"],
        )
        if (
            obj is None
            or obj["hidden"]
            or obj["object_kind"] != "table"
            or parse_bound(obj["native_identity"], body.source_config_version) != bound
        ):
            raise SourceConflict("source_state_invalid")
        return snapshot, ds, dataset, source, discovery, obj

    async def refresh(self, p: Principal, id: UUID, body: DirectRefreshBody) -> DirectRefreshOut:
        if len(set(body.confirm_new_columns)) != len(body.confirm_new_columns):
            raise SourceConflict("validation_failed")
        async with self.db.in_tenant(p.tenant_id) as tx:
            snapshot, ds, dataset, source, discovery, obj = await self._context(tx, p, id, body)
            features = await _current_features(tx, snapshot, p)
            now = await tx.fetchval("SELECT clock_timestamp()")
            query = decide(snapshot.principal, ds, "query", snapshot.grants, now)
            can_add = (
                snapshot.principal.account_role == "owner"
                and "df.policy.manage" in features
                and query.allowed
                and isinstance(query.rows, exp.Boolean)
                and query.rows.this is True
                and decide_resource(
                    snapshot.principal, "source", str(source["id"]), "manage", snapshot.grants, now
                )
            )
            if body.confirm_new_columns and not can_add:
                raise SourceConflict("permission_denied")
            old = await tx.fetch(
                """SELECT id,name,source_column,ordinal,logical_type,engine_type,
                nullable,semantic_type,
                sensitivity,suspected_credential,is_system,removed_at FROM df.dataset_columns
                WHERE dataset_id=$1 ORDER BY ordinal,id LIMIT 10001 FOR UPDATE""",
                id,
            )
            current = await tx.fetch(
                """SELECT name,logical_type,native_type,nullable FROM df.source_object_columns
                WHERE object_id=$1 ORDER BY ordinal LIMIT 1001""",
                obj["id"],
            )
            if len(old) > 10000 or len(current) > 1000 or not current:
                raise SourceConflict("source_state_invalid")
            by_raw = {r["name"]: r for r in current}
            active = {_raw(r): r for r in old if r["removed_at"] is None and not r["is_system"]}
            if len(active) != sum(r["removed_at"] is None and not r["is_system"] for r in old):
                raise SourceConflict("source_state_invalid")
            prior_raw = dataset["schema_drift"]
            prior = json.loads(prior_raw) if isinstance(prior_raw, str) else prior_raw
            if prior is not None and (
                not isinstance(prior, dict)
                or prior.get("table_removed") is True
                or prior.get("native_identity_changed") is True
            ):
                # A dropped/recreated relation is a new identity, even if its
                # latest shape looks identical. No historical grant transfer.
                raise SourceConflict("source_state_invalid")
            prior_ids = prior.get("changed_type_column_ids", []) if prior else []
            if not isinstance(prior_ids, list) or any(not isinstance(v, str) for v in prior_ids):
                raise SourceConflict("source_state_invalid")
            prior_typed = set(prior_ids)
            if not set(dataset["required_filters"]) <= {r["name"] for r in active.values()}:
                raise SourceConflict("source_state_invalid")
            known = {_raw(r) for r in old}
            used = {r["name"] for r in old}
            candidates = {
                raw: r for raw, r in by_raw.items() if raw not in known and not _hard_new(r)
            }
            if not set(body.confirm_new_columns) <= set(candidates):
                # Previously retired/excluded columns never reappear through
                # a request, including the old raw name after a drop/re-add.
                raise SourceConflict("validation_failed")
            changed = []
            dropped = []
            for raw, row in active.items():
                latest = by_raw.get(raw)
                engine = _engine(latest["logical_type"], latest["native_type"]) if latest else None
                if latest is None or engine is None:
                    dropped.append((raw, row))
                elif (
                    latest["logical_type"] != row["logical_type"]
                    or engine != row["engine_type"]
                    or str(row["id"]) in prior_typed
                ):
                    changed.append((raw, row, latest))
            affected = {r["name"] for _, r in dropped} | {r["name"] for _, r, _ in changed}
            if affected & set(dataset["required_filters"]):
                # Never weaken or silently reinterpret a required filter.
                raise SourceConflict("source_state_invalid")
            current_names = {raw: r["name"] for raw, r in active.items()}
            for raw, row in dropped:
                await tx.execute(
                    """UPDATE df.dataset_columns SET removed_at=clock_timestamp(),
                    updated_at=clock_timestamp() WHERE id=$1""",
                    row["id"],
                )
                current_names.pop(raw)
            for raw, row, latest in changed:
                # Old row/column grants point to the old UUID. A new type
                # receives a new identifier and at least masked pending.
                await tx.execute(
                    """UPDATE df.dataset_columns SET name=$2,removed_at=clock_timestamp(),
                    is_system=true,updated_at=clock_timestamp() WHERE id=$1""",
                    row["id"],
                    f"_df_retired_{row['id'].hex}",
                )
                engine = _engine(latest["logical_type"], latest["native_type"])
                if engine is None:
                    raise SourceConflict("source_state_invalid")
                await _new_column(
                    tx,
                    p.tenant_id,
                    id,
                    row["name"],
                    row["ordinal"],
                    latest,
                    classify(Column(raw, engine)),
                    old=row,
                )
            for raw, row in active.items():
                if raw in {r for r, _ in dropped} | {r for r, _, _ in changed}:
                    continue
                latest = by_raw[raw]
                if latest["nullable"] != row["nullable"]:
                    await tx.execute(
                        "UPDATE df.dataset_columns SET nullable=$2,updated_at=clock_timestamp() "
                        "WHERE id=$1",
                        row["id"],
                        latest["nullable"],
                    )
            ordinal = max((r["ordinal"] for r in old), default=0)
            for raw, latest in by_raw.items():
                if raw in known:
                    continue
                hard = _hard_new(latest)
                if not hard and raw not in body.confirm_new_columns:
                    continue
                ordinal += 1
                engine = _engine(latest["logical_type"], latest["native_type"]) or "UNKNOWN"
                name = _unique(_key(raw, "c"), used)
                rule = classify(Column(raw, engine))
                if hard:
                    await _new_column(
                        tx, p.tenant_id, id, name, ordinal, latest, rule, tombstone=True
                    )
                else:
                    await _new_column(tx, p.tenant_id, id, name, ordinal, latest, rule)
                    used.add(name)
                    current_names[raw] = name
            pending = sorted(set(candidates) - set(body.confirm_new_columns))
            drift = (
                {
                    "reason": "source_schema_changed",
                    "discovery_id": str(discovery["id"]),
                    "columns_added": True,
                }
                if pending
                else None
            )
            primary = (
                [current_names[k] for k in obj["primary_key"]]
                if all(k in current_names for k in obj["primary_key"])
                else []
            )
            old_physical = json.loads(dataset["physical"])
            physical = old_physical | {"discovery_id": str(discovery["id"])}
            await tx.execute(
                """UPDATE df.datasets SET physical=$2::jsonb,primary_key=$3,schema_drift=$4::jsonb,
                row_estimate=$5,updated_at=clock_timestamp() WHERE id=$1""",
                id,
                json.dumps(physical),
                primary,
                json.dumps(drift) if drift else None,
                obj["row_estimate"] if (obj["row_estimate"] or 0) >= 0 else None,
            )
            await record(
                tx,
                tenant_id=p.tenant_id,
                actor=Actor("member", str(p.user_id), p.name),
                action="dataset.refresh",
                target_type="dataset",
                target_id=str(id),
                detail={
                    "config_version": body.source_config_version,
                    "old_discovery_id": old_physical["discovery_id"],
                    "discovery_id": str(discovery["id"]),
                    "removed": len(dropped),
                    "retired": len(changed),
                    "confirmed_additions": len(body.confirm_new_columns),
                    "pending_review": bool(pending),
                },
            )
            await tx.execute(
                "UPDATE df.tenants SET policy_version=policy_version+1 WHERE id=$1", p.tenant_id
            )
        detail = await CatalogRead(self.db).detail(p, id)
        return DirectRefreshOut(
            **detail.model_dump(),
            refresh_pending=bool(pending),
            reviewable_new_columns=pending if can_add else [],
        )
