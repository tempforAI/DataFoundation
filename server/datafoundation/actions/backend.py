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
from uuid import UUID

from sqlglot import exp

from datafoundation.config import Settings
from datafoundation.connect.action_postgres import execute_postgres_action
from datafoundation.connect.credentials import CredentialEpoch, read_credential_epoch
from datafoundation.connect.egress import EgressPolicy, Rule, policy_from_settings
from datafoundation.connect.file_http_source import _load_slots
from datafoundation.connect.http.action import HttpAction
from datafoundation.connect.native_identity import BoundIdentity, parse_bound
from datafoundation.connect.repository import SourceConflict, load_password
from datafoundation.connect.source import PostgresConfig, parse_database_config
from datafoundation.connect.source_slots import SOURCE_SLOTS, SourceBusy
from datafoundation.policy.decision import ColumnRule, PolicyError, decide, decide_resource
from datafoundation.policy.repository import Snapshot, load_snapshot_tx
from datafoundation.store import Database, Row, Tx
from datafoundation.store.sealing import DecryptError

from .params import ActionFailure, masked
from .runs import Caller, Outcome, Preview, _allowed
from .sql import TableShape, parse_action
from .target_guard import RegisteredTarget, current_target


@dataclass(frozen=True)
class Prepared:
    tenant: UUID
    source: Row
    policy: EgressPolicy
    snapshot: Snapshot
    tx: Tx
    credential_epoch: CredentialEpoch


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
                    s.max_concurrency,s.allow_actions,s.lifecycle,
                    a.version AS action_version,a.enabled,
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
            epoch = await self._epoch(tx)
            if caller.credential_epoch is not None and caller.credential_epoch != epoch:
                raise ActionFailure("permission_denied")
            yield Prepared(caller.tenant, source, policy, snap, tx, epoch)

    async def _epoch(self, tx: Tx) -> CredentialEpoch:
        try:
            return await read_credential_epoch(
                tx, self.settings.master_key, self.settings.master_key_previous, for_write=True
            )
        except DecryptError:
            raise ActionFailure("permission_denied") from None

    async def _authorize_epoch(self, prepared: Prepared) -> None:
        # Same transaction owns the ordinary authorization/source locks. This
        # fresh READ COMMITTED statement doesn't create a second metadata Tx.
        if await self._epoch(prepared.tx) != prepared.credential_epoch:
            raise ActionFailure("permission_denied")

    async def _shape(
        self, p: Prepared, target: dict[str, Any]
    ) -> tuple[TableShape, tuple[RegisteredTarget, ...], BoundIdentity]:
        name = target.get("target_table")
        if not isinstance(name, str) or name.count(".") != 1:
            raise ActionFailure("action_sql_forbidden")
        schema, table = name.split(".")
        row, columns, registered, native_identity = await current_target(
            p.tx, p.tenant, p.source["id"], p.source["config_version"], schema, table
        )
        if (
            parse_bound(target.get("native_identity"), p.source["config_version"])
            != native_identity
        ):
            raise ActionFailure("action_changed")
        return (
            TableShape(
                schema,
                table,
                frozenset(c["name"] for c in columns),
                tuple(row["primary_key"]),
                True,
                row["table_engine"],
            ),
            registered,
            native_identity,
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
        shape, registered, native_identity = await self._shape(p, target)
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
            previous=self.settings.master_key_previous,
        )
        await self._authorize_epoch(p)
        # The current metadata authorization transaction holds source/tenant
        # locks. Never wait across them for a process-local native slot.
        try:
            lease = await SOURCE_SLOTS.acquire(
                caller.tenant, p.source["id"], p.source["max_concurrency"], weight=1, timeout_s=0
            )
        except SourceBusy:
            raise ActionFailure("source_busy") from None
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
            expected_identity=native_identity,
            source_lease=lease,
            authorize=lambda: self._authorize_epoch(p),
        )
        if not preview:
            return result
        if result.status != "succeeded":
            raise ActionFailure(result.code)
        await self._authorize_epoch(p)
        rows = await self._protect_preview(
            p,
            caller,
            shape,
            result.preview_rows,
            json.loads(action["params_schema"]),
            params,
            registered,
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
        registered: tuple[RegisteredTarget, ...],
    ) -> tuple[dict[str, Any], ...]:
        # Apply a conservative intersection of any registered dataset column
        # rules for this physical target. Restricted row predicates cannot be
        # evaluated safely over the partial preview row: omit all row values.
        rules: dict[str, ColumnRule] = {name: ColumnRule.VISIBLE for name in shape.columns}
        now = await p.tx.fetchval("SELECT clock_timestamp()")
        for binding in registered:
            item = binding.row
            ds = next((d for d in p.snapshot.datasets if d.id == item["id"]), None)
            if ds is None or item["required_filters"]:
                return ()
            decision = decide(p.snapshot.principal, ds, "query", p.snapshot.grants, now)
            if (
                not decision.allowed
                or not isinstance(decision.rows, exp.Boolean)
                or decision.rows.this is not True
                or decision.relations
            ):
                return ()
            current: dict[str, ColumnRule] = {}
            for col in binding.columns:
                raw = col["source_column"] or col["name"]
                chosen = decision.cols.get(col["id"], ColumnRule.HIDDEN)
                # Old removed IDs and new pending identities are never
                # silently collapsed into one visible raw source name.
                if (
                    col["removed_at"] is not None
                    or col["is_system"]
                    or col["sensitivity_pending"]
                    or col["suspected_credential"]
                    or col["sensitivity"] == "secret"
                ):
                    chosen = ColumnRule.HIDDEN
                elif col["sensitivity"] == "masked":
                    chosen = min(chosen, ColumnRule.MASK)
                current[raw] = min(current.get(raw, ColumnRule.VISIBLE), chosen)
            for name in rules:
                rules[name] = min(rules[name], current.get(name, ColumnRule.HIDDEN))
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

        protected = [
            {
                k: "***" if rules[k] == ColumnRule.MASK else clean(v)
                for k, v in row.items()
                if rules.get(k, ColumnRule.HIDDEN) != ColumnRule.HIDDEN
            }
            for row in rows[:20]
        ]
        return tuple(row for row in protected if row)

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
            previous=self.settings.master_key_previous,
        )
        await self._authorize_epoch(p)
        adapter = HttpAction(config, slots, p.policy, authorize=lambda: self._authorize_epoch(p))
        target = json.loads(action["target"])
        endpoint = target.get("write_endpoint")
        if not isinstance(endpoint, str):
            raise ActionFailure("action_target_not_found")
        if preview:
            await adapter.preview(endpoint, params)
            await self._authorize_epoch(p)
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

    async def validate_target(self, action: Row, caller: Caller, tx: Tx) -> None:
        # Revalidate metadata-only target proof at reused preview / confirmation
        # boundaries as well as immediately before real dispatch.
        target = json.loads(action["target"])
        if target["kind"] != "sql":
            return
        async with self._prepare(action, caller, tx) as prepared:
            await self._shape(prepared, target)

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
