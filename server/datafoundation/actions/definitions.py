"""Tenant-authorized action definition lifecycle; enable only after author trial."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from datafoundation.audit.oplog import Actor, record
from datafoundation.connect.http.spec import _scan, validate_spec
from datafoundation.connect.native_identity import parse_bound
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.service import _active
from datafoundation.policy.decision import PolicyError, decide_resource
from datafoundation.policy.repository import Snapshot, load_snapshot_tx
from datafoundation.store import Database, Row, Tx
from datafoundation.tenancy.principal import Principal

from .params import _TEMPLATE, ActionFailure, schema_validate
from .sql import TableShape, parse_action
from .target_guard import current_target


@dataclass(frozen=True)
class Definition:
    key: str
    name: str
    description: str
    source_id: UUID
    target: dict[str, Any]
    params_schema: dict[str, Any]
    confirm_template: str
    irreversible: bool = True
    idempotency_key_template: str = ""
    max_affected_rows: int | None = None
    timeout_seconds: int = 10
    agent_enabled: bool = False

    def __post_init__(self) -> None:
        if (
            not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", self.key)
            or not 1 <= len(self.name) <= 50
            or not 10 <= len(self.description) <= 500
            or not isinstance(self.source_id, UUID)
            or type(self.irreversible) is not bool
            or type(self.agent_enabled) is not bool
            or type(self.timeout_seconds) is not int
            or not 1 <= self.timeout_seconds <= 30
        ):
            raise ActionFailure("validation_failed")
        kind = self.target.get("kind")
        if kind == "sql":
            if (
                set(self.target) - {"kind", "statement", "target_table", "where_mode"}
                or not isinstance(self.target.get("statement"), str)
                or not isinstance(self.target.get("target_table"), str)
                or type(self.max_affected_rows) is not int
                or not 1 <= self.max_affected_rows <= 1000
            ):
                raise ActionFailure("validation_failed")
        elif kind == "http":
            if (
                set(self.target) != {"kind", "write_endpoint"}
                or not isinstance(self.target["write_endpoint"], str)
                or self.max_affected_rows is not None
            ):
                raise ActionFailure("validation_failed")
        else:
            raise ActionFailure("validation_failed")
        schema_validate(self.params_schema, self.max_affected_rows or 1000)
        props = self.params_schema.get("properties", {})
        for template, limit, allow_rows in (
            (self.confirm_template, 300, True),
            (self.idempotency_key_template, 200, False),
        ):
            if len(template) > limit or (allow_rows and not template):
                raise ActionFailure("validation_failed")
            if "{{" in _TEMPLATE.sub("", template) or "}}" in _TEMPLATE.sub("", template):
                raise ActionFailure("validation_failed")
            for item in _TEMPLATE.finditer(template):
                name = item[2]
                if name is None:
                    if not allow_rows:
                        raise ActionFailure("validation_failed")
                elif name not in props or (not allow_rows and props[name].get("x-df-sensitive")):
                    raise ActionFailure("validation_failed")


class Definitions:
    def __init__(self, db: Database) -> None:
        self.db = db

    @staticmethod
    async def _has_feature(tx: Tx, principal: Principal) -> bool:
        return bool(
            await tx.fetchval(
                """SELECT EXISTS(SELECT 1 FROM df.org_members m WHERE m.id=$1 AND m.status='active'
               AND (m.identity='owner' OR EXISTS(SELECT 1 FROM df.feature_grants f
               WHERE 'df.action.manage'=ANY(f.features) AND (f.role_key=m.identity
               OR f.role_key IN (SELECT role_key FROM df.org_member_roles
                 WHERE user_id=m.id)))))""",
                principal.user_id,
            )
        )

    async def _capabilities(
        self, tx: Tx, row: Row, snap: Snapshot, now: datetime, has_feature: bool
    ) -> dict[str, Any]:
        result = _view(row)
        my_actions = [
            action
            for action in ("discover", "manage", "write")
            if decide_resource(snap.principal, "action", str(row["id"]), action, snap.grants, now)
        ]
        result["my_actions"] = my_actions
        result["enable_ready"] = None
        if has_feature and "manage" in my_actions:
            # The same exact source/version proof used by mutation. Only report
            # the boolean, never an audit receipt or another member's params.
            try:
                await self._proof(
                    tx,
                    row["id"],
                    {
                        "version": row["version"],
                        "config_version": row["source_config_version"],
                        "lifecycle": row["source_lifecycle"],
                        "allow_actions": row["source_allow_actions"],
                    },
                )
                target = json.loads(row["target"])
                if target["kind"] == "sql":
                    name = target.get("target_table")
                    if not isinstance(name, str) or name.count(".") != 1:
                        raise ActionFailure("action_sql_forbidden")
                    schema, table = name.split(".")
                    _shape, _cols, _registered, native = await current_target(
                        tx,
                        snap.principal.tenant_id,
                        row["source_id"],
                        row["source_config_version"],
                        schema,
                        table,
                    )
                    if (
                        parse_bound(target.get("native_identity"), row["source_config_version"])
                        != native
                    ):
                        raise ActionFailure("action_changed")
            except ActionFailure:
                result["enable_ready"] = False
            else:
                result["enable_ready"] = True
        return result

    async def _permission(self, tx: Tx, principal: Principal, id: UUID | None = None) -> Snapshot:
        try:
            await _active(tx, principal)
            await tx.fetchval(
                "SELECT id FROM df.tenants WHERE id=$1 FOR UPDATE", principal.tenant_id
            )
            feature = await self._has_feature(tx, principal)
            if not principal.has("df.action.manage") or not feature:
                raise ActionFailure("permission_denied")
            snap = await load_snapshot_tx(tx, principal.tenant_id, principal.user_id, "web")
            now = await tx.fetchval("SELECT clock_timestamp()")
            if id is not None and not decide_resource(
                snap.principal, "action", str(id), "manage", snap.grants, now
            ):
                raise ActionFailure("action_not_found")
            return snap
        except (PolicyError, SourceConflict):
            raise ActionFailure("permission_denied") from None

    async def _source(self, tx: Tx, snap: Snapshot, definition: Definition) -> Row:
        now = await tx.fetchval("SELECT clock_timestamp()")
        if not decide_resource(
            snap.principal, "source", str(definition.source_id), "discover", snap.grants, now
        ):
            raise ActionFailure("source_state_invalid")
        source = await tx.fetchrow(
            "SELECT id,type,config::text,config_version,lifecycle,allow_actions "
            "FROM df.sources WHERE id=$1 FOR SHARE",
            definition.source_id,
        )
        if source is None or source["lifecycle"] != "enabled" or not source["allow_actions"]:
            raise ActionFailure("source_state_invalid")
        target = definition.target
        bound_target = dict(target)
        if target["kind"] == "http":
            if source["type"] != "http_api":
                raise ActionFailure("source_state_invalid")
            spec = json.loads(source["config"])
            validate_spec(spec)
            endpoint = next(
                (
                    ep
                    for ep in spec.get("write_endpoints", [])
                    if ep["key"] == target["write_endpoint"]
                ),
                None,
            )
            if endpoint is None:
                raise ActionFailure("action_target_not_found")
            params = set(definition.params_schema.get("properties", {}))
            for field in ("path", "query", "headers", "body", "existence_check"):
                _scan(endpoint.get(field), "/target/" + field, params)
        else:
            if source["type"] != "postgresql" or target["target_table"].count(".") != 1:
                raise ActionFailure("action_sql_forbidden")
            schema, table = target["target_table"].split(".")
            shape, cols, _registered, native_identity = await current_target(
                tx, snap.principal.tenant_id, source["id"], source["config_version"], schema, table
            )
            parse_action(
                target["statement"],
                "postgresql",
                target["target_table"],
                TableShape(
                    schema,
                    table,
                    frozenset(c["name"] for c in cols),
                    tuple(shape["primary_key"]),
                    shape["object_kind"] == "table",
                    shape["table_engine"],
                ),
                definition.params_schema,
                target.get("where_mode", "key"),
            )
            bound_target["native_identity"] = native_identity.json()
        return {**source, "bound_target": bound_target}

    async def _audit(
        self, tx: Tx, principal: Principal, id: UUID, event: str, **detail: object
    ) -> None:
        await record(
            tx,
            tenant_id=principal.tenant_id,
            actor=Actor("member", str(principal.user_id), principal.name),
            action=event,
            target_type="action",
            target_id=str(id),
            detail=detail,
        )

    async def create(self, principal: Principal, definition: Definition) -> UUID:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            snap = await self._permission(tx, principal)
            source = await self._source(tx, snap, definition)
            id = await tx.fetchval(
                """INSERT INTO df.actions(tenant_id,key,name,description,source_id,target,
                    params_schema,
                    confirm_template,irreversible,idempotency_key_template,max_affected_rows,
                    timeout_seconds,agent_enabled,owner_id,created_by)
                    VALUES($1,$2,$3,$4,$5,$6::jsonb,$7::jsonb,$8,$9,$10,$11,$12,$13,$14,$14)
                    ON CONFLICT(tenant_id,key) DO NOTHING RETURNING id""",
                principal.tenant_id,
                definition.key,
                definition.name,
                definition.description,
                definition.source_id,
                json.dumps(source["bound_target"]),
                json.dumps(definition.params_schema),
                definition.confirm_template,
                definition.irreversible,
                definition.idempotency_key_template,
                definition.max_affected_rows,
                definition.timeout_seconds,
                definition.agent_enabled,
                principal.user_id,
            )
            if not isinstance(id, UUID):
                raise ActionFailure("validation_failed")
            await self._audit(tx, principal, id, "action.create")
            return id

    async def set_enabled(self, principal: Principal, id: UUID, enabled: bool) -> None:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._permission(tx, principal, id)
            row = await tx.fetchrow(
                """SELECT a.version,a.source_id,a.target::text,s.config_version,
                    s.lifecycle,s.allow_actions
                    FROM df.actions a
                    JOIN df.sources s ON s.id=a.source_id AND s.tenant_id=a.tenant_id
                    WHERE a.id=$1 FOR UPDATE OF a,s""",
                id,
            )
            if row is None:
                raise ActionFailure("action_not_found")
            if enabled:
                await self._proof(tx, id, row)
                target = json.loads(row["target"])
                if target["kind"] == "sql":
                    name = target.get("target_table")
                    if not isinstance(name, str) or name.count(".") != 1:
                        raise ActionFailure("action_sql_forbidden")
                    schema, table = name.split(".")
                    _shape, _cols, _registered, native = await current_target(
                        tx,
                        principal.tenant_id,
                        row["source_id"],
                        row["config_version"],
                        schema,
                        table,
                    )
                    if parse_bound(target.get("native_identity"), row["config_version"]) != native:
                        raise ActionFailure("action_changed")
            await tx.execute(
                "UPDATE df.actions SET enabled=$2,updated_at=clock_timestamp() WHERE id=$1",
                id,
                enabled,
            )
            await self._audit(tx, principal, id, "action.enable" if enabled else "action.disable")

    @staticmethod
    async def _proof(tx: Tx, id: UUID, row: Row) -> None:
        if row["lifecycle"] != "enabled" or not row["allow_actions"]:
            raise ActionFailure("source_state_invalid")
        if not await tx.fetchval(
            """SELECT EXISTS(SELECT 1 FROM df.audit_log WHERE action='action.author_preview'
               AND target_id=$1 AND detail->>'version'=$2
               AND detail->>'source_config_version'=$3)""",
            str(id),
            str(row["version"]),
            str(row["config_version"]),
        ):
            raise ActionFailure("action_disabled")

    async def update(
        self,
        principal: Principal,
        id: UUID,
        definition: Definition,
        expected_version: int,
        *,
        enabled: bool | None = None,
    ) -> None:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            snap = await self._permission(tx, principal, id)
            old = await tx.fetchrow(
                """SELECT key,source_id,enabled,version,target::text,params_schema::text,
                    confirm_template,
                    irreversible,idempotency_key_template,max_affected_rows,timeout_seconds
                    FROM df.actions WHERE id=$1 FOR UPDATE""",
                id,
            )
            if old is None:
                raise ActionFailure("action_not_found")
            if (
                old["key"] != definition.key
                or old["source_id"] != definition.source_id
                or old["version"] != expected_version
            ):
                raise ActionFailure("action_changed")
            source = await self._source(tx, snap, definition)
            old_target = json.loads(old["target"])
            bound_target = source["bound_target"]
            if (
                bound_target["kind"] == "sql"
                and (
                    parse_bound(old_target.get("native_identity"))
                    != parse_bound(bound_target["native_identity"])
                )
                and enabled is not False
            ):
                # A historical/moved SQL relation may be rebound only by an
                # explicit disabled definition edit, which bumps version and
                # requires a new author trial. Never silently rewrite identity.
                raise ActionFailure("action_changed")
            # In addition to contract fields, safety-related confirmation,
            # idempotency and timeout edits invalidate prior author trials.
            changed = (
                old_target != bound_target
                or json.loads(old["params_schema"]) != definition.params_schema
                or old["confirm_template"] != definition.confirm_template
                or old["max_affected_rows"] != definition.max_affected_rows
                or old["irreversible"] != definition.irreversible
                or old["idempotency_key_template"] != definition.idempotency_key_template
                or old["timeout_seconds"] != definition.timeout_seconds
            )
            requested_enabled = old["enabled"] if enabled is None else enabled
            if requested_enabled and changed:
                raise ActionFailure("action_changed")
            if requested_enabled and not old["enabled"]:
                await self._proof(tx, id, {**source, "version": expected_version})
            await tx.execute(
                """UPDATE df.actions SET name=$2,description=$3,target=$4::jsonb,
                    params_schema=$5::jsonb,
                    confirm_template=$6,irreversible=$7,idempotency_key_template=$8,max_affected_rows=$9,
                    timeout_seconds=$10,agent_enabled=$11,version=version+$12,enabled=$13,updated_at=clock_timestamp()
                    WHERE id=$1""",
                id,
                definition.name,
                definition.description,
                json.dumps(source["bound_target"]),
                json.dumps(definition.params_schema),
                definition.confirm_template,
                definition.irreversible,
                definition.idempotency_key_template,
                definition.max_affected_rows,
                definition.timeout_seconds,
                definition.agent_enabled,
                1 if changed else 0,
                requested_enabled,
            )
            await self._audit(
                tx, principal, id, "action.update", version=expected_version + (1 if changed else 0)
            )

    async def delete(self, principal: Principal, id: UUID) -> None:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            await self._permission(tx, principal, id)
            result = await tx.fetchval("DELETE FROM df.actions WHERE id=$1 RETURNING id", id)
            if result is None:
                raise ActionFailure("action_not_found")
            await self._audit(tx, principal, id, "action.delete")

    async def get(self, principal: Principal, id: UUID) -> dict[str, Any]:
        async with self.db.in_tenant(principal.tenant_id) as tx:
            try:
                await _active(tx, principal)
                snap = await load_snapshot_tx(tx, principal.tenant_id, principal.user_id, "web")
                now = await tx.fetchval("SELECT clock_timestamp()")
                if not decide_resource(
                    snap.principal, "action", str(id), "discover", snap.grants, now
                ):
                    raise ActionFailure("action_not_found")
            except (PolicyError, SourceConflict):
                raise ActionFailure("action_not_found") from None
            row = await tx.fetchrow(
                """SELECT a.*,a.target::text,a.params_schema::text,s.key AS source_key,
                    s.name AS source_name,m.name AS owner_name,
                    s.config_version AS source_config_version,
                    s.lifecycle AS source_lifecycle,s.allow_actions AS source_allow_actions
                    FROM df.actions a
                    JOIN df.sources s ON s.id=a.source_id AND s.tenant_id=a.tenant_id
                    LEFT JOIN df.org_members m ON m.id=a.owner_id AND m.tenant_id=a.tenant_id
                    WHERE a.id=$1""",
                id,
            )
            if row is None:
                raise ActionFailure("action_not_found")
            feature = principal.has("df.action.manage") and await self._has_feature(tx, principal)
            return await self._capabilities(tx, row, snap, now, feature)

    async def list(
        self,
        principal: Principal,
        *,
        source_id: UUID | None = None,
        enabled: bool | None = None,
        agent_enabled: bool | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        if not 1 <= limit <= 200 or offset < 0:
            raise ActionFailure("validation_failed")
        async with self.db.in_tenant(principal.tenant_id) as tx:
            try:
                await _active(tx, principal)
                snap = await load_snapshot_tx(tx, principal.tenant_id, principal.user_id, "web")
                now = await tx.fetchval("SELECT clock_timestamp()")
            except (PolicyError, SourceConflict):
                raise ActionFailure("permission_denied") from None
            rows = await tx.fetch(
                """SELECT a.*,a.target::text,a.params_schema::text,s.key AS source_key,
                    s.name AS source_name,m.name AS owner_name,
                    s.config_version AS source_config_version,
                    s.lifecycle AS source_lifecycle,s.allow_actions AS source_allow_actions
                    FROM df.actions a
                    JOIN df.sources s ON s.id=a.source_id AND s.tenant_id=a.tenant_id
                    LEFT JOIN df.org_members m ON m.id=a.owner_id AND m.tenant_id=a.tenant_id
                    WHERE ($1::uuid IS NULL OR a.source_id=$1)
                    AND ($2::boolean IS NULL OR a.enabled=$2)
                    AND ($3::boolean IS NULL OR a.agent_enabled=$3)
                  ORDER BY a.created_at DESC,a.id""",
                source_id,
                enabled,
                agent_enabled,
            )
            visible = [
                row
                for row in rows
                if decide_resource(
                    snap.principal, "action", str(row["id"]), "discover", snap.grants, now
                )
            ]
            feature = principal.has("df.action.manage") and await self._has_feature(tx, principal)
            return [
                await self._capabilities(tx, row, snap, now, feature)
                for row in visible[offset : offset + limit]
            ], len(visible)


def _view(row: Row) -> dict[str, Any]:
    allowed = (
        "id",
        "key",
        "name",
        "description",
        "target",
        "params_schema",
        "confirm_template",
        "irreversible",
        "idempotency_key_template",
        "max_affected_rows",
        "timeout_seconds",
        "agent_enabled",
        "enabled",
        "version",
        "created_at",
        "updated_at",
    )
    result = {key: row[key] for key in allowed}
    result["source"] = {
        "id": row["source_id"],
        "key": row["source_key"],
        "name": row["source_name"],
    }
    result["owner"] = {"id": row["owner_id"], "name": row["owner_name"] or ""}
    result["warnings"] = []
    for key in ("target", "params_schema"):
        if isinstance(result[key], str):
            result[key] = json.loads(result[key])
    if isinstance(result["target"], dict):
        result["target"] = {k: v for k, v in result["target"].items() if k != "native_identity"}
    return result
