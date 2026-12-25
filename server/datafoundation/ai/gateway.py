"""One structured model gateway with PG quota, authorization and append-only usage.

No external provider is selected here. A concrete provider must be explicitly
composed; the phase-one default is the deterministic fake.
"""

from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Protocol
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from datafoundation.ai.context import Prompt, scrub_text, verify_prompt
from datafoundation.ai.errors import AiError
from datafoundation.ai.reservation_cleanup import recover_reservations
from datafoundation.ai.schema import check_schema, parse, validate
from datafoundation.audit.oplog import Actor, record
from datafoundation.clock import SYSTEM_CLOCK, Clock
from datafoundation.policy.decision import PolicyError, decide, decide_resource
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Database, Tx
from datafoundation.tenancy.features import expand_features

_PROVIDER_NAMES = {"fake", "openai_compatible", "anthropic"}
_STATUSES = {"ok", "truncated", "refused", "error", "invalid_output"}


@dataclass(frozen=True)
class Caller:
    tenant: UUID
    user: UUID
    request: UUID
    resource: UUID | None = None


@dataclass(frozen=True)
class ProviderReply:
    text: str = field(repr=False)
    input_tokens: int = 0
    output_tokens: int = 0
    outcome: str = "ok"
    retryable: bool = False
    retry_after: float | None = None
    usage_known: bool = True


class Provider(Protocol):
    name: str
    model: str

    async def complete(
        self, prompt: Prompt, schema: Mapping[str, Any], repair: tuple[str, ...] = ()
    ) -> ProviderReply: ...


@dataclass(frozen=True)
class Completion:
    output: dict[str, Any] = field(repr=False)
    input_tokens: int
    output_tokens: int
    provider: str
    model: str
    prompt_version: str


@dataclass(frozen=True)
class _Access:
    month: datetime
    day: datetime
    monthly: int
    daily: int
    enabled: bool
    version: tuple[int, ...]


async def _access(tx: Tx, caller: Caller, prompt: Prompt, clock: Clock) -> _Access:
    try:
        snapshot = await load_snapshot_tx(tx, caller.tenant, caller.user, "web")
        p = snapshot.principal
        rows = await tx.fetch("SELECT role_key,features FROM df.feature_grants")
        roles = p.roles | {p.account_role}
        features = expand_features(
            p.account_role,
            (f for r in rows if r["role_key"] in roles for f in r["features"]),
            (f for r in rows for f in r["features"]),
        )
        now = clock.now()
        permitted = False
        resource_versions: tuple[int, ...] = ()
        if prompt.task == "connect.api_spec":
            permitted = "df.source.manage" in features
        elif prompt.task == "connect.master_data" and caller.resource is not None:
            binding = await tx.fetchrow(
                """SELECT s.config_version,o.ontology_seq FROM df.sources s
                   JOIN df.zens_ontology_cache o ON o.tenant_id=s.tenant_id
                   JOIN df.zens_installations i ON i.tenant_id=s.tenant_id
                   WHERE s.id=$1 AND i.status='active' AND 'ontology.read'=ANY(i.scopes)
                   AND i.synced_at>clock_timestamp()-interval '15 minutes'
                   AND o.ontology_seq>0 AND o.checked_at>clock_timestamp()-interval '10 minutes'""",
                caller.resource,
            )
            permitted = (
                binding is not None
                and "df.source.manage" in features
                and decide_resource(
                    p, "source", str(caller.resource), "manage", snapshot.grants, now
                )
            )
            if binding is not None:
                resource_versions = (binding["config_version"], binding["ontology_seq"])
        elif prompt.task == "catalog.describe_table" and caller.resource is not None:
            ds = next((d for d in snapshot.datasets if d.id == caller.resource), None)
            if ds is not None:
                permitted = decide(p, ds, "manage", snapshot.grants, now).allowed
                source = await tx.fetchval("SELECT source_id FROM df.datasets WHERE id=$1", ds.id)
                if source is not None and "df.source.manage" in features:
                    permitted = permitted or decide_resource(
                        p, "source", str(source), "manage", snapshot.grants, now
                    )
        if not permitted:
            raise AiError("permission_denied")
        timezone = ZoneInfo(p.timezone)
    except (PolicyError, ZoneInfoNotFoundError):
        raise AiError("permission_denied") from None
    row = await tx.fetchrow(
        "SELECT features,monthly_token_limit,user_daily_token_limit FROM df.ai_settings"
    )
    if row is None:
        raise AiError("ai_disabled")
    flags = json.loads(row["features"]) if isinstance(row["features"], str) else row["features"]
    key = "connect" if prompt.feature.startswith("ai.connect_") else "catalog"
    if not isinstance(flags, dict) or flags.get(key) is not True:
        raise AiError("ai_disabled")
    local = now.astimezone(timezone)
    day = local.replace(hour=0, minute=0, second=0, microsecond=0)
    month = day.replace(day=1)
    return _Access(
        month,
        day,
        row["monthly_token_limit"],
        row["user_daily_token_limit"],
        True,
        (p.authz_version, p.policy_version, *resource_versions),
    )


async def _lock(tx: Tx, tenant: UUID) -> None:
    await tx.fetchval("SELECT pg_advisory_xact_lock(df.advisory_key($1))", f"ai_quota:{tenant}")


async def _quota(tx: Tx, caller: Caller, access: _Access, estimate: int) -> None:
    row = await tx.fetchrow(
        """WITH budgets AS (
             SELECT user_id,created_at,input_tokens::bigint+output_tokens AS tokens
               FROM df.ai_usage WHERE created_at >= LEAST($1::timestamptz,$2::timestamptz)
             UNION ALL
             SELECT user_id,created_at,reserved_tokens::bigint AS tokens
               FROM df.ai_usage_reservations
               WHERE created_at >= LEAST($1::timestamptz,$2::timestamptz)
           )
           SELECT COALESCE(sum(tokens) FILTER(WHERE created_at >=$1),0) AS monthly,
             COALESCE(sum(tokens) FILTER(WHERE created_at >=$2 AND user_id=$3),0) AS daily
           FROM budgets""",
        access.month,
        access.day,
        caller.user,
    )
    if (
        row is None
        or (access.monthly and row["monthly"] + estimate > access.monthly)
        or (access.daily and row["daily"] + estimate > access.daily)
    ):
        raise AiError("ai_quota_exceeded")


async def _expire(tx: Tx) -> None:
    await recover_reservations(tx)


class Gateway:
    def __init__(
        self,
        db: Database,
        provider: Provider,
        *,
        clock: Clock = SYSTEM_CLOCK,
        enabled: bool = True,
        concurrency: int = 4,
        timeout: float = 60,
        retries: int = 2,
        max_output_tokens: int = 8000,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if provider.name not in _PROVIDER_NAMES or not 1 <= len(provider.model) <= 100:
            raise AiError("ai_unavailable")
        if (
            not 1 <= concurrency <= 32
            or not 0 < timeout <= 120
            or not 0 <= retries <= 5
            or not 1 <= max_output_tokens <= 64_000
        ):
            raise ValueError("invalid AI bounds")
        self.db, self.provider, self.clock = db, provider, clock
        self.enabled, self.timeout, self.retries = enabled, timeout, retries
        self.sleep = sleep
        self.max_output_tokens = max_output_tokens
        self.slots = asyncio.Semaphore(concurrency)
        self.failures: deque[datetime] = deque()
        self.open_until: datetime | None = None

    def _failure(self) -> None:
        now = self.clock.now()
        self.failures.append(now)
        while self.failures and self.failures[0] < now - timedelta(seconds=60):
            self.failures.popleft()
        if len(self.failures) >= 5:
            self.open_until = now + timedelta(seconds=60)

    async def _attempt(
        self,
        caller: Caller,
        prompt: Prompt,
        schema: Mapping[str, Any],
        repair: tuple[str, ...],
        remaining: float,
    ) -> tuple[ProviderReply, tuple[str, ...], object]:
        # Reserve in a short transaction. Use UTF-8 byte count as a conservative
        # upper estimate for input plus the output cap and repair diagnostics.
        estimate = (
            len(prompt.system.encode())
            + sum(len(m.encode()) for m in prompt.messages)
            + prompt.max_output
            + sum(len(x.encode()) for x in repair)
        )
        if not 1 <= estimate <= 2_000_000:
            raise AiError("ai_context_too_large")
        denied: AiError | None = None
        reservation: UUID | None = None
        async with self.db.in_tenant(caller.tenant) as tx:
            await _lock(tx, caller.tenant)
            access = await _access(tx, caller, prompt, self.clock)
            await _expire(tx)
            try:
                await _quota(tx, caller, access, estimate)
            except AiError as exc:
                denied = exc
            if denied is None:
                reservation = await tx.fetchval(
                    """WITH n AS (SELECT clock_timestamp() AS t)
                       INSERT INTO df.ai_usage_reservations
                        (tenant_id,user_id,request_id,reserved_tokens,created_at,expires_at)
                       SELECT $1,$2,$3,$4,t,t+interval '5 minutes' FROM n RETURNING id""",
                    caller.tenant,
                    caller.user,
                    caller.request,
                    estimate,
                )
                if not isinstance(reservation, UUID):
                    raise AiError("llm_error")
                if prompt.suspect_refs:
                    await record(
                        tx,
                        tenant_id=caller.tenant,
                        action="ai.injection_suspect",
                        actor=Actor("member", str(caller.user)),
                        target_type="ai_task",
                        target_id=prompt.task,
                        detail={"refs": list(prompt.suspect_refs)},
                        request_id=caller.request,
                    )
        if denied is not None:
            raise denied
        if reservation is None:
            raise AiError("llm_error")
        # Provider runs strictly outside all PG transactions/locks.
        start = self.clock.now()
        try:
            async with asyncio.timeout(min(self.timeout, remaining)):
                reply = await self.provider.complete(prompt, schema, repair)
        except Exception:
            reply = ProviderReply("", outcome="error", retryable=True, usage_known=False)
        if (
            not isinstance(reply, ProviderReply)
            or reply.outcome not in _STATUSES
            or type(reply.input_tokens) is not int
            or type(reply.output_tokens) is not int
            or not 0 <= reply.input_tokens <= 2_000_000
            or not 0 <= reply.output_tokens <= 2_000_000
            or type(reply.usage_known) is not bool
        ):
            reply = ProviderReply("", outcome="error", usage_known=False)
        issues: tuple[str, ...] = ()
        value: object = None
        outcome = reply.outcome
        if not reply.usage_known:
            outcome = "error"
        if outcome == "ok" and reply.output_tokens > prompt.max_output:
            outcome = "truncated"
        if outcome == "ok":
            try:
                value = parse(reply.text)
                issues = validate(value, schema)
            except AiError:
                issues = ("$: invalid structured output",)
            if issues:
                outcome = "invalid_output"
        elapsed = max(0, int((self.clock.now() - start).total_seconds() * 1000))
        # Atomically settle actual known usage; uncertain admissions retain the
        # reservation budget and an audit marker, never a fake zero-token usage.
        async with self.db.in_tenant(caller.tenant) as tx:
            await _lock(tx, caller.tenant)
            row = await tx.fetchrow(
                "SELECT id,created_at FROM df.ai_usage_reservations WHERE id=$1 AND user_id=$2 "
                "AND request_id=$3 FOR UPDATE",
                reservation,
                caller.user,
                caller.request,
            )
            if row is None:
                raise AiError("llm_error")
            stale = False
            try:
                current = await _access(tx, caller, prompt, self.clock)
                stale = current.version != access.version
            except AiError:
                stale = True
            if reply.usage_known:
                await tx.execute(
                    """INSERT INTO df.ai_usage(tenant_id,feature,task,user_id,channel,provider,
                         model,input_tokens,output_tokens,latency_ms,outcome,prompt_version,
                         request_id,created_at)
                       VALUES($1,$2,$3,$4,'web',$5,$6,$7,$8,$9,$10,$11,$12,$13)""",
                    caller.tenant,
                    prompt.feature,
                    prompt.task,
                    caller.user,
                    self.provider.name,
                    self.provider.model,
                    reply.input_tokens,
                    reply.output_tokens,
                    elapsed,
                    outcome,
                    prompt.version,
                    caller.request,
                    row["created_at"],
                )
                await tx.execute("DELETE FROM df.ai_usage_reservations WHERE id=$1", reservation)
            else:
                await tx.execute(
                    "UPDATE df.ai_usage_reservations SET status='uncertain' WHERE id=$1",
                    reservation,
                )
                await record(
                    tx,
                    tenant_id=caller.tenant,
                    action="ai.provider_usage_unknown",
                    actor=Actor("member", str(caller.user)),
                    target_type="ai_task",
                    target_id=prompt.task,
                    request_id=caller.request,
                )
        if stale:
            raise AiError("permission_denied")
        if outcome != reply.outcome:
            reply = ProviderReply(
                reply.text,
                reply.input_tokens,
                reply.output_tokens,
                outcome,
                reply.retryable,
                reply.retry_after,
                reply.usage_known,
            )
        return reply, issues, value

    async def complete(
        self, caller: Caller, prompt: Prompt, schema: Mapping[str, Any]
    ) -> Completion:
        if not self.enabled:
            raise AiError("ai_disabled")
        if not all(isinstance(v, UUID) for v in (caller.tenant, caller.user, caller.request)):
            raise AiError("permission_denied")
        if self.open_until is not None:
            if self.clock.now() < self.open_until:
                raise AiError("llm_error")
            self.open_until = None
            self.failures.clear()
        check_schema(schema)
        verify_prompt(prompt)
        prompt = replace(prompt, max_output=min(prompt.max_output, self.max_output_tokens))
        try:
            await asyncio.wait_for(self.slots.acquire(), timeout=10)
        except TimeoutError:
            raise AiError("llm_error") from None
        i = 0
        deadline = self.clock.now() + timedelta(seconds=self.timeout)
        repair: tuple[str, ...] = ()
        input_tokens = output_tokens = 0
        try:
            while True:
                remaining = (deadline - self.clock.now()).total_seconds()
                if remaining <= 0:
                    raise AiError("llm_error")
                reply, issues, value = await self._attempt(
                    caller, prompt, schema, repair, remaining
                )
                input_tokens += reply.input_tokens
                output_tokens += reply.output_tokens
                # Only consecutive llm_error responses count toward the circuit;
                # successful/refused/truncated/invalid-output are not transport failure.
                if reply.outcome != "error":
                    self.failures.clear()
                    self.open_until = None
                if reply.outcome == "ok" and isinstance(value, dict):
                    self.failures.clear()
                    self.open_until = None
                    return Completion(
                        value,
                        input_tokens,
                        output_tokens,
                        self.provider.name,
                        self.provider.model,
                        prompt.version,
                    )
                if reply.outcome == "invalid_output":
                    if repair:
                        raise AiError("ai_output_invalid")
                    raw = scrub_text(reply.text[:4000]).replace("<", "\\u003c")
                    repair = (
                        *((issues or ("$: invalid structured output",))[:4]),
                        f'<data kind="previous" ref="repair">{raw}</data>',
                    )
                    if (
                        len(prompt.system) + sum(map(len, prompt.messages)) + sum(map(len, repair))
                        > prompt.max_input
                    ):
                        raise AiError("ai_output_invalid")
                    continue
                if reply.outcome == "truncated":
                    raise AiError("llm_output_truncated")
                if reply.outcome == "refused":
                    raise AiError("llm_refused")
                self._failure()
                if not reply.retryable or i >= self.retries or self.open_until is not None:
                    raise AiError("llm_error")
                delay = reply.retry_after
                delay = delay if delay is not None and 0 <= delay <= 10 else min(2**i, 10)
                if (deadline - self.clock.now()).total_seconds() <= delay:
                    raise AiError("llm_error")
                await self.sleep(delay)
                i += 1
        finally:
            self.slots.release()
