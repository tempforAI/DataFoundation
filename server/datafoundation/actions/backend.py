"""Concrete trusted backend for the internal action state machine.

Only reviewed PostgreSQL and declarative HTTP source types are dispatched.
Every dispatch rereads current tenant policy and source credential generation;
no caller-supplied network destination or driver is accepted.
"""

from __future__ import annotations

import json
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from typing import Any

from sqlglot import exp

from datafoundation.config import Settings
from datafoundation.connect.action_postgres import execute_postgres_action
from datafoundation.connect.egress import EgressPolicy, Rule, policy_from_settings
from datafoundation.connect.file_http_source import _load_slots
from datafoundation.connect.http.action import HttpAction
from datafoundation.connect.repository import SourceConflict, load_password
from datafoundation.connect.source import PostgresConfig, parse_database_config
from datafoundation.policy.decision import ColumnRule, PolicyError, decide, decide_resource
from datafoundation.policy.repository import Snapshot, load_snapshot_tx
from datafoundation.store import Database, Row, Tx
from datafoundation.store.sealing import DecryptError

from .params import ActionFailure, masked
from .runs import Caller, Outcome, Preview, _allowed
from .sql import TableShape, parse_action


@dataclass(frozen=True)
class Prepared:
    source: Row
    policy: EgressPolicy
    snapshot: Snapshot
    tx: Tx


class ProductionBackend:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db, self.settings = db, settings

    @asynccontextmanager
    async def _prepare(
        self, action: Row, caller: Caller, existing: Tx | None = None
    ) -> AsyncIterator[Prepared]:
        # Proposal already owns action/source row locks in its transaction;
        # opening a second transaction here would deadlock against those locks.
        async with (
            nullcontext(existing) if existing is not None else self.db.in_tenant(caller.tenant)
        ) as tx:
            try:
                snap = await load_snapshot_tx(tx, caller.tenant, caller.user, caller.channel)
                now = await tx.fetchval("SELECT clock_timestamp()")
                if not decide_resource(
                    snap.principal,
                    "action",
                    str(action["id"]),
                    "manage" if caller.author_trial else "write",
                    snap.grants,
                    now,
                ) or (caller.author_trial and not await _allowed(tx, caller, action["id"])):
                    raise ActionFailure("permission_denied")
            except PolicyError:
                raise ActionFailure("permission_denied") from None
            source = await tx.fetchrow(
                """SELECT s.id,s.type,s.config::text,s.credential_version,s.config_version,
                    s.allow_actions,s.lifecycle,a.version AS action_version,a.enabled,
                    a.agent_enabled,a.target::text AS target,a.params_schema::text AS params_schema
                  FROM df.sources s JOIN df.actions a
                    ON a.source_id=s.id AND a.tenant_id=s.tenant_id
                  WHERE a.id=$1 AND s.id=$2 FOR SHARE OF a,s""",
                action["id"],
                action["source_id"],
            )
            if (
                source is None
                or source["action_version"] != action["version"]
                or source["config_version"] != action["source_config_version"]
                or json.loads(source["target"]) != json.loads(action["target"])
                or json.loads(source["params_schema"]) != json.loads(action["params_schema"])
            ):
                raise ActionFailure("action_changed")
            if (
                (not source["enabled"] and not caller.author_trial)
                or not source["allow_actions"]
                or source["lifecycle"] != "enabled"
                or (caller.channel == "agent" and not source["agent_enabled"])
            ):
                raise ActionFailure("source_disabled")
            rules = await tx.fetch(
                """SELECT kind,host,cidr::text FROM df.tenant_egress_rules
                    WHERE expires_at IS NULL OR expires_at>clock_timestamp() ORDER BY id"""
            )
            policy = policy_from_settings(
                self.settings,
                platform_allow=tuple(
                    Rule.parse(r["host"] or r["cidr"]) for r in rules if r["kind"] == "allow"
                ),
                platform_restrict=tuple(
                    Rule.parse(r["host"] or r["cidr"]) for r in rules if r["kind"] == "restrict"
                ),
            )
            yield Prepared(source, policy, snap, tx)

    async def _shape(self, p: Prepared, target: dict[str, Any]) -> TableShape:
        name = target.get("target_table")
        if not isinstance(name, str) or name.count(".") != 1:
            raise ActionFailure("action_sql_forbidden")
        schema, table = name.split(".")
        row = await p.tx.fetchrow(
            """SELECT o.id,o.primary_key,o.table_engine,o.object_kind
            FROM df.source_objects o JOIN df.source_discoveries d ON d.id=o.discovery_id
                AND d.tenant_id=o.tenant_id
            WHERE d.source_id=$1 AND d.config_version=$2 AND d.status='succeeded'
                AND d.id=(SELECT id FROM df.source_discoveries
                    WHERE source_id=$1 AND config_version=$2 AND status='succeeded'
                    ORDER BY seq DESC LIMIT 1)
                AND o.schema_name=$3 AND o.object_name=$4 LIMIT 1""",
            p.source["id"],
            p.source["config_version"],
            schema,
            table,
        )
        if row is None or row["object_kind"] != "table":
            raise ActionFailure("action_sql_forbidden")
        columns = await p.tx.fetch(
            "SELECT name FROM df.source_object_columns WHERE object_id=$1", row["id"]
        )
        return TableShape(
            schema,
            table,
            frozenset(c["name"] for c in columns),
            tuple(row["primary_key"]),
            True,
            row["table_engine"],
        )

    async def _sql(
        self,
        p: Prepared,
        action: Row,
        params: dict[str, Any],
        caller: Caller,
        *,
        preview: bool,
        expected: int | None,
    ) -> Any:
        if p.source["type"] != "postgresql":
            raise ActionFailure("source_type_unsupported")
        target = json.loads(action["target"])
        shape = await self._shape(p, target)
        plan = parse_action(
            target["statement"],
            "postgresql",
            target["target_table"],
            shape,
            json.loads(action["params_schema"]),
            target.get("where_mode", "key"),
        )
        config = parse_database_config("postgresql", p.policy.mode, json.loads(p.source["config"]))
        if not isinstance(config, PostgresConfig):
            raise ActionFailure("source_type_unsupported")
        password = await load_password(
            p.tx,
            caller.tenant,
            p.source["id"],
            p.source["credential_version"],
            self.settings.master_key,
        )
        result = await execute_postgres_action(
            config,
            password,
            p.policy,
            plan,
            params,
            preview=preview,
            expected=expected,
            max_rows=action["max_affected_rows"],
            timeout=action["timeout_seconds"],
        )
        if not preview:
            return result
        if result.status != "succeeded":
            raise ActionFailure(result.code)
        rows = await self._protect_preview(
            p, caller, shape, result.preview_rows, json.loads(action["params_schema"]), params
        )
        return Preview(result.affected, rows)

    async def _protect_preview(
        self,
        p: Prepared,
        caller: Caller,
        shape: TableShape,
        rows: tuple[dict[str, Any], ...],
        schema: dict[str, Any],
        params: dict[str, Any],
    ) -> tuple[dict[str, Any], ...]:
        # Apply a conservative intersection of any registered dataset column
        # rules for this physical target. Restricted row predicates cannot be
        # evaluated safely over the partial preview row: omit all row values.
        ids = await p.tx.fetch(
            """SELECT id FROM df.datasets WHERE source_id=$1 AND kind='federated'
               AND physical->>'schema'=$2 AND physical->>'table'=$3""",
            p.source["id"],
            shape.schema,
            shape.name,
        )
        rules: dict[str, ColumnRule] = {name: ColumnRule.VISIBLE for name in shape.columns}
        now = await p.tx.fetchval("SELECT clock_timestamp()")
        for item in ids:
            ds = next((d for d in p.snapshot.datasets if d.id == item["id"]), None)
            if ds is None:
                return ()
            decision = decide(p.snapshot.principal, ds, "query", p.snapshot.grants, now)
            if (
                not decision.allowed
                or not isinstance(decision.rows, exp.Boolean)
                or decision.rows.this is not True
            ):
                return ()
            columns = {c.physical: c for c in ds.columns}
            for name in rules:
                c = columns.get(name)
                chosen = decision.cols.get(c.id, ColumnRule.HIDDEN) if c else ColumnRule.HIDDEN
                rules[name] = min(rules[name], chosen)
        sensitive = [
            value for key, value in params.items() if masked(schema, params).get(key) == "***"
        ]

        def clean(value: Any) -> Any:
            if any(value == s for s in sensitive):
                return "***"
            if isinstance(value, dict):
                return {k: clean(v) for k, v in value.items()}
            if isinstance(value, float) and not math.isfinite(value):
                return None
            if value is None or isinstance(value, (bool, int, float)):
                return value
            return str(value)[:200]

        return tuple(
            {
                k: "***" if rules[k] == ColumnRule.MASK else clean(v)
                for k, v in row.items()
                if rules.get(k, ColumnRule.HIDDEN) != ColumnRule.HIDDEN
            }
            for row in rows[:20]
        )

    async def _http(
        self,
        p: Prepared,
        action: Row,
        params: dict[str, Any],
        caller: Caller,
        *,
        preview: bool,
        idempotency_key: str = "",
    ) -> Preview | Outcome:
        if p.source["type"] != "http_api":
            raise ActionFailure("source_type_unsupported")
        config = json.loads(p.source["config"])
        slots = await _load_slots(
            p.tx,
            caller.tenant,
            p.source["id"],
            p.source["credential_version"],
            self.settings.master_key,
            config,
        )
        adapter = HttpAction(config, slots, p.policy)
        target = json.loads(action["target"])
        endpoint = target.get("write_endpoint")
        if not isinstance(endpoint, str):
            raise ActionFailure("action_target_not_found")
        if preview:
            await adapter.preview(endpoint, params)
            return Preview(None)
        result = await adapter.execute(endpoint, params, idempotency_key)
        return Outcome(
            "succeeded"
            if result.status == "succeeded"
            else "unknown"
            if result.status == "unknown"
            else "failed",
            result.code,
            http_status=result.http_status,
        )

    async def preview(self, action: Row, params: dict[str, Any], caller: Caller, tx: Tx) -> Preview:
        try:
            async with self._prepare(action, caller, tx) as p:
                if json.loads(action["target"])["kind"] == "sql":
                    result = await self._sql(p, action, params, caller, preview=True, expected=None)
                else:
                    result = await self._http(p, action, params, caller, preview=True)
                if not isinstance(result, Preview):
                    raise ActionFailure("action_execution_failed")
                return result
        except (SourceConflict, DecryptError):
            raise ActionFailure("action_execution_failed") from None

    async def execute(
        self,
        action: Row,
        params: dict[str, Any],
        expected: int | None,
        idempotency_key: str,
        caller: Caller,
    ) -> Outcome:
        if caller.trial:
            return Outcome("failed", "permission_denied")
        try:
            async with self._prepare(action, caller) as p:
                if json.loads(action["target"])["kind"] == "sql":
                    result = await self._sql(
                        p, action, params, caller, preview=False, expected=expected
                    )
                    return Outcome(
                        "succeeded"
                        if result.status == "succeeded"
                        else "unknown"
                        if result.status == "unknown"
                        else "failed",
                        result.code,
                        result.affected,
                    )
                result = await self._http(
                    p, action, params, caller, preview=False, idempotency_key=idempotency_key
                )
                if not isinstance(result, Outcome):
                    return Outcome("failed", "action_execution_failed")
                return result
        except (ActionFailure, SourceConflict, DecryptError) as exc:
            code = exc.code if isinstance(exc, ActionFailure) else "action_execution_failed"
            return Outcome("failed", code)
