"""Register one already-discovered PostgreSQL table; never attach or execute user SQL."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from datafoundation.ai.catalog_rules import Column, Rule, classify
from datafoundation.ai.context import scrub_text
from datafoundation.audit.oplog import Actor, record
from datafoundation.connect.catalog_read import CatalogRead, DatasetDetail, _current_features
from datafoundation.connect.direct_types import engine_type as _engine
from datafoundation.connect.native_identity import BoundIdentity, parse_bound
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.service import _active
from datafoundation.jobs.queue import enqueue
from datafoundation.policy.decision import (
    ColumnRule,
    ColumnSpec,
    DatasetSpec,
    decide,
    decide_resource,
)
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Database, Row, Tx
from datafoundation.tenancy.principal import Principal

_NAME = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
_SYSTEM = re.compile(r"^(?:_df_|df_|pg_)", re.I)
_LIMIT = 2000


class DatasetRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: UUID
    method: Literal["table", "view_sql", "endpoint"]
    source_config_version: StrictInt = Field(ge=1)
    object_id: UUID | None = None
    view_sql: str | None = Field(default=None, max_length=100000)
    endpoint: str | None = Field(default=None, max_length=63)
    name: str | None = Field(default=None, min_length=1, max_length=63)
    label: str = Field(default="", max_length=50)
    description: str = Field(default="", max_length=1000)
    primary_key: list[str] | None = Field(default=None, max_length=1000)
    hidden_columns: list[str] = Field(default_factory=list, max_length=1000)
    required_filters: list[str] = Field(default_factory=list, max_length=5)


class RegisteredDataset(DatasetDetail):
    catalog_job_id: UUID | None = None


@dataclass(frozen=True)
class RegisteredColumn:
    id: UUID
    name: str
    raw: str
    engine_type: str
    logical_type: str
    nullable: bool
    rule: Rule


def _key(raw: str, prefix: str) -> str:
    if scrub_text(raw) != raw:
        return prefix + "_" + hashlib.sha256(raw.encode()).hexdigest()[:12]
    key = re.sub(r"[^a-z0-9_]+", "_", unicodedata.normalize("NFKC", raw).casefold()).strip("_")
    if not key or not key[0].isalpha() or _SYSTEM.match(key):
        key = prefix + "_" + key
    return key[:63].rstrip("_") or prefix


def _unique(base: str, used: set[str]) -> str:
    key = base
    for idx in range(2, 2002):
        if key not in used:
            return key
        suffix = f"_{idx}"
        key = base[: 63 - len(suffix)].rstrip("_") + suffix
    raise SourceConflict("dataset_name_taken")


def _columns(rows: list[Row], hidden: list[str]) -> list[RegisteredColumn]:
    if (
        len(rows) > 1000
        or len(set(hidden)) != len(hidden)
        or not set(hidden) <= {r["name"] for r in rows}
    ):
        raise SourceConflict("validation_failed")
    result = []
    used: set[str] = set()
    for row in rows:
        raw = row["name"]
        engine = _engine(row["logical_type"], row["native_type"])
        # Do not register unknown physical types or source-internal names.
        if raw in hidden or raw.casefold().startswith("_df_") or engine is None:
            continue
        name = _unique(_key(raw, "c"), used)
        used.add(name)
        rule = classify(Column(raw, engine))
        if scrub_text(raw) != raw:
            rule = Rule("text", "secret", "疑似凭证字段", True, True)
        result.append(
            RegisteredColumn(uuid4(), name, raw, engine, row["logical_type"], row["nullable"], rule)
        )
    if not result:
        raise SourceConflict("validation_failed")
    return result


class CatalogRegistration:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def register(
        self,
        principal: Principal,
        body: DatasetRegistration,
        *,
        catalog_ready: bool = False,
        request_id: UUID | None = None,
    ) -> RegisteredDataset:
        if body.method == "view_sql":
            raise SourceConflict("dataset_sql_forbidden")
        if (
            body.method != "table"
            or body.object_id is None
            or body.endpoint is not None
            or body.view_sql is not None
        ):
            raise SourceConflict("validation_failed")
        if body.name is not None and (
            not _NAME.fullmatch(body.name) or body.name.startswith("df_")
        ):
            raise SourceConflict("validation_failed")
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await _active(tx, principal)
            # Tenant policy writers and all registrations use this lock, making
            # physical uniqueness and read-after-write policy generation atomic.
            await tx.fetchval(
                "SELECT id FROM df.tenants WHERE id=$1 FOR UPDATE", principal.tenant_id
            )
            snapshot = await load_snapshot_tx(tx, principal.tenant_id, principal.user_id, "web")
            if "df.dataset.manage" not in await _current_features(tx, snapshot, principal):
                raise SourceConflict("permission_denied")
            now = await tx.fetchval("SELECT clock_timestamp()")
            source_ref = str(body.source_id)
            if not decide_resource(
                snapshot.principal, "source", source_ref, "discover", snapshot.grants, now
            ):
                raise SourceConflict("source_not_found")
            if not decide_resource(
                snapshot.principal, "source", source_ref, "manage", snapshot.grants, now
            ):
                raise SourceConflict("permission_denied")
            source = await tx.fetchrow(
                """SELECT id,key,type,lifecycle,config_version,connectivity_status,
                connectivity_config_version,discovery_status FROM df.sources WHERE id=$1
                AND lifecycle<>'deleted' FOR UPDATE""",
                body.source_id,
            )
            if source is None:
                raise SourceConflict("source_not_found")
            if (
                source["type"] != "postgresql"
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
                body.source_id,
            )
            if (
                discovery is None
                or discovery["status"] != "succeeded"
                or discovery["truncated"]
                or discovery["config_version"] != body.source_config_version
            ):
                raise SourceConflict("source_state_invalid")
            obj = await tx.fetchrow(
                """SELECT id,schema_name,object_name,object_kind,hidden,primary_key,row_estimate,
                native_identity::text
                FROM df.source_objects WHERE id=$1 AND discovery_id=$2 FOR SHARE""",
                body.object_id,
                discovery["id"],
            )
            if obj is None or obj["hidden"]:
                raise SourceConflict("source_object_not_found")
            if obj["object_kind"] != "table" or not obj["schema_name"] or not obj["object_name"]:
                raise SourceConflict("source_state_invalid")
            native_identity = parse_bound(obj["native_identity"], body.source_config_version)
            if native_identity is None:
                raise SourceConflict("source_state_invalid")
            # Prevent a second logical dataset bound to the same table from
            # escaping grants, masks or row constraints on its first binding.
            if await tx.fetchval(
                """SELECT EXISTS(SELECT 1 FROM df.datasets WHERE source_id=$1 AND kind='federated'
                AND (origin='view_sql' OR (physical->>'schema'=$2 AND physical->>'table'=$3)))""",
                body.source_id,
                obj["schema_name"],
                obj["object_name"],
            ):
                raise SourceConflict("dataset_name_taken")
            if (
                await tx.fetchval("SELECT count(*) FROM df.datasets WHERE kind='federated'")
                >= _LIMIT
            ):
                raise SourceConflict("permission_denied")
            used = {
                r["name"]
                for r in await tx.fetch(
                    "SELECT name FROM df.datasets WHERE space=$1", source["key"]
                )
            }
            name = body.name or _unique(_key(obj["object_name"], "t"), used)
            if name in used:
                raise SourceConflict("dataset_name_taken")
            discovered = await tx.fetch(
                """SELECT name,logical_type,native_type,nullable FROM df.source_object_columns
                WHERE object_id=$1 ORDER BY ordinal LIMIT 1001""",
                body.object_id,
            )
            columns = _columns(discovered, body.hidden_columns)
            mapping = {c.raw: c.name for c in columns}
            discovered_pk = list(obj["primary_key"])
            primary = (
                [mapping[k] for k in discovered_pk]
                if all(k in mapping for k in discovered_pk)
                else []
            )
            # Only publish the actual discovered PK. No guessed/unverified key.
            if body.primary_key is not None and body.primary_key != primary:
                raise SourceConflict("validation_failed")
            dataset_id = uuid4()
            ds = DatasetSpec(
                principal.tenant_id,
                dataset_id,
                source["key"],
                name,
                "federated",
                tuple(
                    ColumnSpec(
                        c.id,
                        c.name,
                        c.raw,
                        c.engine_type,
                        c.rule.sensitivity,
                        semantic_type=c.rule.semantic_type,
                    )
                    for c in columns
                ),
            )
            decision = decide(snapshot.principal, ds, "discover", snapshot.grants, now)
            if not decision.discoverable:
                # No self-grant or implicit owner_id bypass. The existing
                # source manage permission is not a dataset discover grant.
                raise SourceConflict("permission_denied")
            query = decide(snapshot.principal, ds, "query", snapshot.grants, now)
            allowed_filters = {
                c.name
                for c in columns
                if query.cols.get(c.id) == ColumnRule.VISIBLE
                and decision.cols.get(c.id) == ColumnRule.VISIBLE
                and c.rule.sensitivity != "secret"
            }
            if (
                len(set(body.required_filters)) != len(body.required_filters)
                or not set(body.required_filters) <= allowed_filters
            ):
                raise SourceConflict("validation_failed")
            await self._insert(
                tx,
                principal,
                body,
                source,
                obj,
                discovery,
                dataset_id,
                name,
                primary,
                columns,
                discovered,
                native_identity,
            )
            # Reuse the actual catalog job type. Registration itself remains
            # available with local classification when no worker is mounted.
            job = None
            manage = decide(snapshot.principal, ds, "manage", snapshot.grants, now)
            if catalog_ready and request_id is not None and manage.allowed and len(columns) <= 500:
                job = await enqueue(
                    tx,
                    tenant_id=principal.tenant_id,
                    kind="ai_catalog",
                    target_id=dataset_id,
                    idempotency_key=f"ai_catalog:{principal.tenant_id}:{request_id}",
                    dedupe_key=f"ai_catalog:{principal.tenant_id}:{dataset_id}",
                    requested_by=principal.user_id,
                    payload={"request_id": str(request_id)},
                )
        detail = await CatalogRead(self.db).detail(principal, dataset_id)
        return RegisteredDataset(**detail.model_dump(), catalog_job_id=job)

    async def _insert(
        self,
        tx: Tx,
        principal: Principal,
        body: DatasetRegistration,
        source: Row,
        obj: Row,
        discovery: Row,
        dataset: UUID,
        name: str,
        primary: list[str],
        columns: list[RegisteredColumn],
        discovered: list[Row],
        native_identity: BoundIdentity,
    ) -> None:
        row_estimate = obj["row_estimate"]
        if row_estimate is not None and row_estimate < 0:
            row_estimate = None
        inserted = await tx.fetchval(
            """INSERT INTO df.datasets(id,tenant_id,space,name,kind,origin,source_id,physical,
            owner_id,primary_key,required_filters,label,description,row_estimate,created_by)
            VALUES($1,$2,$3,$4,'federated','table',$5,$6::jsonb,$7,$8,$9,$10,$11,$12,$7)
            ON CONFLICT(tenant_id,space,name) DO NOTHING RETURNING id""",
            dataset,
            principal.tenant_id,
            source["key"],
            name,
            source["id"],
            json.dumps(
                {
                    "schema": obj["schema_name"],
                    "table": obj["object_name"],
                    "config_version": body.source_config_version,
                    "discovery_id": str(discovery["id"]),
                    "native_identity": native_identity.json(),
                }
            ),
            principal.user_id,
            primary,
            body.required_filters,
            body.label,
            body.description,
            row_estimate,
        )
        if inserted is None:
            raise SourceConflict("dataset_name_taken")
        await tx.executemany(
            """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,source_column,
            logical_type,engine_type,nullable,semantic_type,sensitivity,label,sensitivity_pending,
            sensitivity_auto_raised,suspected_credential)
            VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,true,$13,$14)""",
            [
                (
                    c.id,
                    principal.tenant_id,
                    dataset,
                    idx,
                    c.name,
                    c.raw,
                    c.logical_type,
                    c.engine_type,
                    c.nullable,
                    c.rule.semantic_type,
                    c.rule.sensitivity,
                    c.rule.label,
                    c.rule.sensitivity in ("masked", "secret"),
                    c.rule.suspected_credential,
                )
                for idx, c in enumerate(columns, 1)
            ],
        )
        # Persist omissions as removed internal tombstones, so a later
        # rediscovery cannot silently promote hidden/system/unknown columns.
        active = {c.raw for c in columns}
        excluded = [r for r in discovered if r["name"] not in active]
        if excluded:
            await tx.executemany(
                """INSERT INTO df.dataset_columns(id,tenant_id,dataset_id,ordinal,name,
                source_column,logical_type,engine_type,nullable,sensitivity,
                sensitivity_pending,is_system,removed_at)
                VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,'secret',true,true,clock_timestamp())""",
                [
                    (
                        cid,
                        principal.tenant_id,
                        dataset,
                        ordinal,
                        f"_df_excluded_{cid.hex}",
                        row["name"],
                        row["logical_type"],
                        _engine(row["logical_type"], row["native_type"]) or "UNKNOWN",
                        row["nullable"],
                    )
                    for ordinal, row in enumerate(excluded, len(columns) + 1)
                    for cid in (uuid4(),)
                ],
            )
        await tx.execute(
            """INSERT INTO df.lineage_edges(tenant_id,from_type,from_id,to_type,to_id,
            via_type,via_id)
            VALUES($1,'source',$2,'dataset',$3,'registration',$3)""",
            principal.tenant_id,
            str(source["id"]),
            str(dataset),
        )
        await record(
            tx,
            tenant_id=principal.tenant_id,
            actor=Actor("member", str(principal.user_id), principal.name),
            action="dataset.create",
            target_type="dataset",
            target_id=str(dataset),
            detail={
                "source_id": str(source["id"]),
                "object_id": str(obj["id"]),
                "discovery_id": str(discovery["id"]),
                "config_version": body.source_config_version,
                "columns": len(columns),
                "pending_review": True,
            },
        )
        await tx.execute(
            "UPDATE df.tenants SET policy_version=policy_version+1 WHERE id=$1", principal.tenant_id
        )
