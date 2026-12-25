"""Durable action confirmation state machine (06 §7.5–7.8).

External execution is injected through a trusted backend. This module never
accepts a backend or a different parameter set from a page or callback body.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol
from uuid import UUID, uuid4

from datafoundation.audit.oplog import Actor, record
from datafoundation.config import Secret
from datafoundation.connect.credentials import CredentialEpoch, credential_ring, epoch_witness
from datafoundation.jobs.errors import JobFailed, LeaseLost
from datafoundation.jobs.queue import enqueue
from datafoundation.jobs.registry import JobContext, Registry
from datafoundation.policy.decision import PolicyError, decide_resource
from datafoundation.policy.repository import load_snapshot_tx
from datafoundation.store import Database, Row, Tx
from datafoundation.store.key_epoch_db import DbKeyring
from datafoundation.store.sealing import DecryptError, MasterKeyMismatch, Sealed

from .params import ActionFailure, canonical, idem, masked, params_validate, summary

_TERMINAL = {"succeeded", "failed", "unknown", "expired", "canceled", "rejected"}


@dataclass(frozen=True)
class Caller:
    tenant: UUID
    user: UUID
    channel: Literal["web", "agent"]
    request: UUID
    turn: UUID | None = None
    trial: bool = False
    agent_key: str = ""
    zens_request_id: str = ""
    author_trial: bool = False
    # Internal dispatch witness, never supplied by a web/callback body.
    credential_epoch: CredentialEpoch | None = None

    def __post_init__(self) -> None:
        if (
            not all(isinstance(v, UUID) for v in (self.tenant, self.user, self.request))
            or self.channel not in ("web", "agent")
            or (self.channel == "agent" and self.turn is None)
        ):
            raise ActionFailure("permission_denied")
        if self.author_trial and (self.channel != "web" or not self.trial):
            raise ActionFailure("permission_denied")
        if len(self.zens_request_id) > 100 or len(self.agent_key) > 100:
            raise ActionFailure("validation_failed")


@dataclass(frozen=True)
class Preview:
    affected: int | None
    rows: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class Outcome:
    status: Literal["succeeded", "failed", "unknown"]
    code: str = ""
    affected: int | None = None
    http_status: int | None = None


class Backend(Protocol):
    async def preview(
        self, action: Row, params: dict[str, Any], caller: Caller, tx: Tx
    ) -> Preview: ...
    async def execute(
        self,
        action: Row,
        params: dict[str, Any],
        expected: int | None,
        idempotency_key: str,
        caller: Caller,
    ) -> Outcome: ...


@dataclass(frozen=True)
class Run:
    id: UUID
    status: str
    code: str
    previewable: bool
    affected: int | None
    expires_at: datetime
    summary: str = ""
    rows: tuple[dict[str, Any], ...] = ()
    completed_at: datetime | None = None
    irreversible: bool = True
    reused: bool = False


async def _allowed(tx: Tx, caller: Caller, action: UUID) -> bool:
    try:
        snapshot = await load_snapshot_tx(tx, caller.tenant, caller.user, caller.channel)
        now = await tx.fetchval("SELECT clock_timestamp()")
        if caller.author_trial:
            feature = await tx.fetchval(
                """SELECT EXISTS(SELECT 1 FROM df.org_members m WHERE m.id=$1 AND m.status='active'
                   AND (m.identity='owner' OR EXISTS(SELECT 1 FROM df.feature_grants f
                   WHERE 'df.action.manage'=ANY(f.features) AND (f.role_key=m.identity
                   OR f.role_key IN (SELECT role_key FROM df.org_member_roles
                     WHERE user_id=m.id)))))""",
                caller.user,
            )
            if not feature:
                return False
        return decide_resource(
            snapshot.principal,
            "action",
            str(action),
            "manage" if caller.author_trial else "write",
            snapshot.grants,
            now,
        )
    except PolicyError:
        return False


async def _action(tx: Tx, id: UUID) -> Row | None:
    return await tx.fetchrow(
        """SELECT a.id,a.key,a.source_id,a.target::text,a.params_schema::text,
            a.confirm_template,a.idempotency_key_template,a.irreversible,a.max_affected_rows,
            a.timeout_seconds,a.agent_enabled,a.enabled,a.version,s.lifecycle,
            s.allow_actions,s.type,s.config_version AS source_config_version
           FROM df.actions a JOIN df.sources s ON s.id=a.source_id AND s.tenant_id=a.tenant_id
           WHERE a.id=$1 FOR UPDATE OF a,s""",
        id,
    )


async def _run(tx: Tx, id: UUID) -> Row:
    row = await tx.fetchrow("SELECT * FROM df.action_runs WHERE id=$1 FOR UPDATE", id)
    if row is None:
        raise ActionFailure("action_run_not_found")
    return row


def _view(row: Row, text: str = "", rows: tuple[dict[str, Any], ...] = ()) -> Run:
    affected = row["affected_rows"] if row["status"] in _TERMINAL else row["preview_affected_rows"]
    return Run(
        row["id"],
        row["status"],
        row["error_code"],
        row["previewable"],
        affected,
        row["expires_at"],
        text,
        rows,
        row.get("finished_at"),
    )


def _aad(tenant: UUID, run: UUID, version: int) -> bytes:
    return f"{tenant}|{run}|{version}".encode()


async def _seal_params(
    tx: Tx, ring: DbKeyring, tenant: UUID, run: UUID, version: int, params: dict[str, Any]
) -> UUID:
    raw = canonical(params).encode()
    if len(raw) > 262128:
        raise ActionFailure("action_params_invalid")
    try:
        stored = ring.seal_active(raw, _aad(tenant, run, version))
    except (DecryptError, MasterKeyMismatch):
        raise ActionFailure("action_execution_failed") from None
    id = await tx.fetchval(
        """INSERT INTO df.sealed_secrets(tenant_id,owner_kind,owner_id,version,kek_id,
            wrapped_dek,dek_nonce,nonce,ciphertext)
           VALUES($1,'action_params',$2,$3,$4,$5,$6,$7,$8) RETURNING id""",
        tenant,
        run,
        version,
        stored.kek_id,
        stored.wrapped_dek,
        stored.dek_nonce,
        stored.nonce,
        stored.ciphertext,
    )
    if not isinstance(id, UUID):
        raise ActionFailure("action_execution_failed")
    return id


async def _params(tx: Tx, ring: DbKeyring, tenant: UUID, row: Row) -> dict[str, Any]:
    stored = await tx.fetchrow(
        """SELECT kek_id,wrapped_dek,dek_nonce,nonce,ciphertext FROM df.sealed_secrets
        WHERE id=$1 AND owner_kind='action_params' AND owner_id=$2 AND version=$3""",
        row["params_secret_id"],
        row["id"],
        row["action_version"],
    )
    if stored is None:
        raise ActionFailure("action_execution_failed")
    data = Sealed(
        stored["kek_id"],
        stored["wrapped_dek"],
        stored["dek_nonce"],
        stored["nonce"],
        stored["ciphertext"],
    )
    try:
        value = json.loads(ring.open(data, _aad(tenant, row["id"], row["action_version"])))
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (DecryptError, MasterKeyMismatch, ValueError, TypeError):
        raise ActionFailure("action_execution_failed") from None


async def _audit(
    tx: Tx, caller: Caller, action: UUID, run: UUID, event: str, **detail: object
) -> None:
    await record(
        tx,
        tenant_id=caller.tenant,
        actor=Actor("member", str(caller.user)),
        action=event,
        target_type="action",
        target_id=str(action),
        detail={"run_id": str(run), **detail},
        request_id=caller.request,
    )


async def _terminal(
    tx: Tx,
    row: Row,
    caller: Caller,
    status: str,
    code: str,
    *,
    affected: int | None = None,
    http_status: int | None = None,
) -> Run:
    if status not in _TERMINAL:
        raise ValueError("terminal required")
    updated = await tx.fetchrow(
        """UPDATE df.action_runs SET status=$2,error_code=$3,affected_rows=$4,http_status=$5,
            finished_at=clock_timestamp()
            WHERE id=$1 AND status=$6 RETURNING *""",
        row["id"],
        status,
        code,
        affected,
        http_status,
        row["status"],
    )
    if updated is None:
        raise ActionFailure("action_running")
    await _audit(tx, caller, row["action_id"], row["id"], "action." + status, code=code)
    return _view(updated)


def _enabled(action: Row | None, caller: Caller) -> bool:
    return (
        action is not None
        and (bool(action["enabled"]) or caller.author_trial)
        and action["lifecycle"] == "enabled"
        and bool(action["allow_actions"])
        and (caller.channel != "agent" or bool(action["agent_enabled"]))
    )


class Actions:
    def __init__(
        self, db: Database, master: Secret, backend: Backend, *, previous: Secret | None = None
    ) -> None:
        self.db, self.master, self.backend = db, master, backend
        self.previous = previous

    async def _ring(self, tx: Tx, expected: CredentialEpoch | None = None) -> DbKeyring:
        # Every operation that can schedule or perform an effect requires the
        # current configured key to authenticate the actual active DB epoch.
        # A previous key can decrypt older declared envelopes, not authorize a
        # standby process to perform work.
        try:
            ring = await credential_ring(tx, self.master, self.previous, for_write=True)
            if expected is not None and epoch_witness(ring) != expected:
                raise DecryptError("credential unavailable")
            return ring
        except DecryptError:
            raise ActionFailure("action_execution_failed") from None

    async def propose(self, caller: Caller, action_id: UUID, params: dict[str, Any]) -> Run:
        # Lock action/source for serialization. Previews alone are bounded by
        # timeout; no duplicate external preview can run concurrently for the
        # same action, including on separate processes.
        async with self.db.in_tenant(caller.tenant) as tx:
            if not await _allowed(tx, caller, action_id):
                raise ActionFailure("action_not_found")
            action = await _action(tx, action_id)
            if not _enabled(action, caller) or action is None:
                raise ActionFailure("action_disabled")
            schema = json.loads(action["params_schema"])
            normalized = params_validate(schema, params, action["max_affected_rows"] or 1000)
            epoch = epoch_witness(await self._ring(tx))
            key = idem(
                action_id, action["version"], action["idempotency_key_template"], schema, normalized
            )
            if caller.trial:
                key = hashlib.sha256(("trial|" + key).encode()).hexdigest()
            rows = await tx.fetch(
                """SELECT * FROM df.action_runs WHERE action_id=$1 AND idempotency_key=$2
                  AND (status IN ('pending_confirmation','running') OR
                       (status='succeeded' AND finished_at>clock_timestamp()-interval '24 hours'))
                  ORDER BY created_at DESC FOR UPDATE""",
                action_id,
                key,
            )
            now = await tx.fetchval("SELECT clock_timestamp()")
            for previous in rows:
                if previous["status"] == "pending_confirmation":
                    grace = timedelta(seconds=60 if previous["channel"] == "agent" else 0)
                    if now > previous["expires_at"] + grace:
                        await _terminal(tx, previous, caller, "expired", "action_preview_expired")
                        continue
                    # Never expose another initiator's confirmation reference.
                    if previous["requested_by"] != caller.user or previous["trial"] != caller.trial:
                        raise ActionFailure("action_running")
                    if previous["action_version"] != action["version"]:
                        raise ActionFailure("action_changed")
                    frozen = await _params(tx, await self._ring(tx, epoch), caller.tenant, previous)
                    if frozen.get("source_config_version") != action["source_config_version"]:
                        raise ActionFailure("action_changed")
                    validate_target = getattr(self.backend, "validate_target", None)
                    if callable(validate_target):
                        await validate_target(action, caller, tx)
                    return replace(
                        _view(
                            previous,
                            summary(
                                action["confirm_template"],
                                schema,
                                frozen["params"],
                                previous["preview_affected_rows"],
                            ),
                        ),
                        irreversible=bool(action["irreversible"]),
                        reused=True,
                    )
                raise ActionFailure(
                    "action_running" if previous["status"] == "running" else "action_duplicate"
                )
            try:
                async with asyncio.timeout(action["timeout_seconds"]):
                    preview = await self.backend.preview(
                        action, normalized, replace(caller, credential_epoch=epoch), tx
                    )
            except TimeoutError:
                raise ActionFailure("action_execution_failed") from None
            target = json.loads(action["target"])
            previewable = target["kind"] == "sql"
            if previewable:
                if preview.affected is None or preview.affected == 0:
                    raise ActionFailure("action_no_rows_matched")
                if preview.affected < 0 or preview.affected > action["max_affected_rows"]:
                    raise ActionFailure("action_too_many_rows")
            elif preview.affected is not None or preview.rows:
                raise ActionFailure("action_execution_failed")
            text = summary(action["confirm_template"], schema, normalized, preview.affected)
            run = uuid4()
            secret_id = await _seal_params(
                tx,
                await self._ring(tx, epoch),
                caller.tenant,
                run,
                action["version"],
                {"params": normalized, "source_config_version": action["source_config_version"]},
            )
            digest = (
                hashlib.sha256(canonical(preview.rows).encode()).hexdigest()
                if preview.rows
                else None
            )
            row = await tx.fetchrow(
                """INSERT INTO df.action_runs(id,tenant_id,action_id,action_key,action_version,
                    channel,
                    requested_by,params_masked,params_secret_id,turn_id,agent_key,trial,idempotency_key,
                    previewable,preview_affected_rows,preview_digest,propose_request_id,zens_request_id,
                    created_at,expires_at)
                   VALUES($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,
                          statement_timestamp(),statement_timestamp()+interval '30 minutes')
                   RETURNING *""",
                run,
                caller.tenant,
                action_id,
                action["key"],
                action["version"],
                caller.channel,
                caller.user,
                canonical(masked(schema, normalized)),
                secret_id,
                caller.turn,
                caller.agent_key,
                caller.trial,
                key,
                previewable,
                preview.affected,
                digest,
                caller.request,
                caller.zens_request_id,
            )
            if row is None:
                raise ActionFailure("action_execution_failed")
            expiry_job = await enqueue(
                tx,
                tenant_id=caller.tenant,
                kind="action_expire",
                target_id=run,
                idempotency_key=f"action_expire:{run}",
                run_at=row["expires_at"]
                + timedelta(seconds=60 if caller.channel == "agent" else 0),
                requested_by=caller.user,
            )
            if expiry_job is None:
                raise ActionFailure("action_execution_failed")
            await _audit(
                tx,
                caller,
                action_id,
                run,
                "action.propose",
                trial=caller.trial,
                previewable=previewable,
            )
            if caller.author_trial:
                await _audit(
                    tx,
                    caller,
                    action_id,
                    run,
                    "action.author_preview",
                    version=action["version"],
                    source_config_version=action["source_config_version"],
                )
            return replace(
                _view(row, text, preview.rows[:20]), irreversible=bool(action["irreversible"])
            )

    async def confirm(
        self,
        caller: Caller,
        run_id: UUID,
        *,
        external_ref: str | None = None,
        confirm_irreversible: bool = False,
    ) -> Run:
        if external_ref is not None and len(external_ref) > 128:
            raise ActionFailure("validation_failed")
        async with self.db.in_tenant(caller.tenant) as tx:
            row = await _run(tx, run_id)
            if row["channel"] != caller.channel or (
                caller.channel == "web" and row["requested_by"] != caller.user
            ):
                raise ActionFailure("action_run_not_found")
            if row["status"] != "pending_confirmation":
                return _view(row)
            if row["trial"]:
                return await _terminal(tx, row, caller, "canceled", "preview_closed")
            now = await tx.fetchval("SELECT clock_timestamp()")
            grace = timedelta(seconds=60 if row["channel"] == "agent" else 0)
            if now > row["expires_at"] + grace:
                return await _terminal(tx, row, caller, "expired", "action_preview_expired")
            if not await _allowed(tx, caller, row["action_id"]):
                return await _terminal(tx, row, caller, "rejected", "permission_denied")
            action = await _action(tx, row["action_id"])
            if action is None or action["version"] != row["action_version"]:
                return await _terminal(tx, row, caller, "failed", "action_changed")
            if not _enabled(action, caller):
                return await _terminal(tx, row, caller, "failed", "source_disabled")
            if caller.channel == "web" and action["irreversible"] and not confirm_irreversible:
                raise ActionFailure("validation_failed")
            ring = await self._ring(tx)
            epoch = epoch_witness(ring)
            frozen = await _params(tx, ring, caller.tenant, row)
            if frozen.get("source_config_version") != action["source_config_version"]:
                return await _terminal(tx, row, caller, "failed", "action_changed")
            validate_target = getattr(self.backend, "validate_target", None)
            if callable(validate_target):
                try:
                    await validate_target(action, caller, tx)
                except ActionFailure as exc:
                    return await _terminal(tx, row, caller, "failed", exc.code)
            await self._ring(tx, epoch)
            updated = await tx.fetchrow(
                """UPDATE df.action_runs SET status='running',confirmed_by=$2,
                    execute_request_id=$3,external_ref=$4 WHERE id=$1
                    AND status='pending_confirmation' RETURNING *""",
                run_id,
                caller.user,
                caller.request,
                external_ref,
            )
            if updated is None:
                raise ActionFailure("action_running")
            job = await enqueue(
                tx,
                tenant_id=caller.tenant,
                kind="action_execute",
                target_id=run_id,
                idempotency_key=f"action_execute:{run_id}",
                requested_by=caller.user,
            )
            if job is None:
                raise ActionFailure("action_running")
            await _audit(tx, caller, row["action_id"], run_id, "action.confirm")
            return _view(updated)

    async def status(self, tenant: UUID, run_id: UUID) -> Run:
        async with self.db.in_tenant(tenant) as tx:
            row = await tx.fetchrow("SELECT * FROM df.action_runs WHERE id=$1", run_id)
            if row is None:
                raise ActionFailure("action_run_not_found")
            return _view(row)

    async def callback_caller(
        self, tenant: UUID, user: UUID, request: UUID, run_id: UUID, zens_request_id: str = ""
    ) -> Caller:
        # The bridge verifies the user's action JWT and installation; the turn
        # comes from the stored run, never from the request body.
        async with self.db.in_tenant(tenant) as tx:
            row = await tx.fetchrow(
                "SELECT channel,turn_id,agent_key FROM df.action_runs WHERE id=$1", run_id
            )
            if row is None or row["channel"] != "agent" or row["turn_id"] is None:
                raise ActionFailure("action_run_not_found")
            return Caller(
                tenant,
                user,
                "agent",
                request,
                row["turn_id"],
                False,
                row["agent_key"],
                zens_request_id,
            )

    async def cancel_installation(
        self, tenant: UUID, installation: UUID, request: UUID, run_id: UUID, reason: str
    ) -> Run:
        # Only an authenticated installation-scoped protocol adapter calls this.
        if reason not in ("cancelled", "expired"):
            raise ActionFailure("validation_failed")
        async with self.db.in_tenant(tenant) as tx:
            row = await _run(tx, run_id)
            if row["channel"] != "agent":
                raise ActionFailure("action_run_not_found")
            if row["status"] != "pending_confirmation":
                return _view(row)
            status = "canceled"
            code = ""
            changed = await tx.fetchrow(
                """UPDATE df.action_runs SET status=$2,error_code=$3,finished_at=clock_timestamp()
                   WHERE id=$1 AND status='pending_confirmation' RETURNING *""",
                run_id,
                status,
                code,
            )
            if changed is None:
                raise ActionFailure("action_running")
            await record(
                tx,
                tenant_id=tenant,
                actor=Actor("app", str(installation)),
                action="action." + status,
                target_type="action",
                target_id=str(row["action_id"]),
                detail={"run_id": str(run_id), "reason": reason},
                request_id=request,
            )
            return _view(changed)

    async def cancel(self, caller: Caller, run_id: UUID) -> Run:
        async with self.db.in_tenant(caller.tenant) as tx:
            row = await _run(tx, run_id)
            if row["requested_by"] != caller.user:
                if caller.channel != "web" or not await _allowed(
                    tx, replace(caller, trial=True, author_trial=True), row["action_id"]
                ):
                    raise ActionFailure("action_run_not_found")
            if row["status"] != "pending_confirmation":
                return _view(row)
            return await _terminal(tx, row, caller, "canceled", "")

    async def execute_job(self, ctx: JobContext) -> dict[str, Any]:
        run = ctx.job.target_id
        if run is None:
            raise JobFailed("action_run_not_found")
        async with ctx.tenant() as tx:
            await _mine(tx, ctx)
            row = await _run(tx, run)
            if row["status"] != "running":
                return {"status": row["status"]}
            caller = Caller(
                ctx.job.tenant_id,
                row["confirmed_by"],
                row["channel"],
                row["execute_request_id"],
                row["turn_id"],
                False,
                row["agent_key"],
                row["zens_request_id"],
            )
            if row["trial"]:
                result = await _terminal(tx, row, caller, "failed", "permission_denied")
                return {"status": result.status}
            if row["started_at"] is not None:
                result = await _terminal(tx, row, caller, "unknown", "action_outcome_unknown")
                return {"status": result.status}
            action = await _action(tx, row["action_id"])
            if action is None or action["version"] != row["action_version"]:
                result = await _terminal(tx, row, caller, "failed", "action_changed")
                return {"status": result.status}
            if not await _allowed(tx, caller, row["action_id"]) or not _enabled(action, caller):
                result = await _terminal(tx, row, caller, "failed", "permission_denied")
                return {"status": result.status}
            ring = await self._ring(tx)
            epoch = epoch_witness(ring)
            frozen = await _params(tx, ring, caller.tenant, row)
            if frozen.get("source_config_version") != action["source_config_version"]:
                result = await _terminal(tx, row, caller, "failed", "action_changed")
                return {"status": result.status}
            validate_target = getattr(self.backend, "validate_target", None)
            if callable(validate_target):
                try:
                    await validate_target(action, caller, tx)
                except ActionFailure as exc:
                    result = await _terminal(tx, row, caller, "failed", exc.code)
                    return {"status": result.status}
            await self._ring(tx, epoch)
            params = frozen["params"]
            caller = replace(caller, credential_epoch=epoch)
            # Durable before external I/O: after process loss never dispatch again.
            marker = await tx.fetchval(
                """UPDATE df.action_runs SET started_at=clock_timestamp() WHERE id=$1
                    AND status='running' AND started_at IS NULL RETURNING id""",
                run,
            )
            if marker is None:
                raise LeaseLost(str(ctx.job.id))
        try:
            async with asyncio.timeout(action["timeout_seconds"]):
                outcome = await self.backend.execute(
                    action, params, row["preview_affected_rows"], row["idempotency_key"], caller
                )
        except (TimeoutError, Exception):
            # Unknown is the only safe default after dispatch may have occurred.
            outcome = Outcome("unknown", "action_outcome_unknown")
        if outcome.status not in ("succeeded", "failed", "unknown"):
            outcome = Outcome("unknown", "action_outcome_unknown")
        if (
            outcome.status == "succeeded"
            and row["previewable"]
            and outcome.affected != row["preview_affected_rows"]
        ):
            # A trusted SQL backend MUST rollback on a mismatch before returning.
            outcome = Outcome("unknown", "action_outcome_unknown")
        async with ctx.tenant() as tx:
            await _mine(tx, ctx)
            current = await _run(tx, run)
            if current["status"] != "running":
                return {"status": current["status"]}
            code = (
                outcome.code
                if outcome.code
                in (
                    "",
                    "action_preview_stale",
                    "action_changed",
                    "action_execution_failed",
                    "action_outcome_unknown",
                    "source_disabled",
                    "permission_denied",
                )
                else "action_execution_failed"
            )
            result = await _terminal(
                tx,
                current,
                caller,
                outcome.status,
                code,
                affected=outcome.affected,
                http_status=outcome.http_status,
            )
            return {"status": result.status}

    async def expire_job(self, ctx: JobContext) -> dict[str, Any]:
        run = ctx.job.target_id
        if run is None:
            raise JobFailed("action_run_not_found")
        async with ctx.tenant() as tx:
            await _mine(tx, ctx)
            row = await _run(tx, run)
            now = await tx.fetchval("SELECT clock_timestamp()")
            grace = timedelta(seconds=60 if row["channel"] == "agent" else 0)
            if row["status"] != "pending_confirmation" or now < row["expires_at"] + grace:
                return {"expired": 0}
            caller = Caller(
                ctx.job.tenant_id,
                row["requested_by"],
                row["channel"],
                row["propose_request_id"],
                row["turn_id"],
                row["trial"],
            )
            await _terminal(tx, row, caller, "expired", "action_preview_expired")
            return {"expired": 1}

    def register(self, registry: Registry) -> None:
        registry.register("action_execute", self.execute_job, timeout=timedelta(seconds=60))
        registry.register("action_expire", self.expire_job)


async def _mine(tx: Tx, ctx: JobContext) -> None:
    ctx.ensure_lease()
    if not await tx.fetchval(
        """SELECT id FROM df.df_jobs WHERE id=$1 AND locked_by=$2 AND attempts=$3
           AND status='running' AND locked_until>=clock_timestamp() FOR UPDATE""",
        ctx.job.id,
        ctx.job.locked_by,
        ctx.job.attempts,
    ):
        raise LeaseLost(str(ctx.job.id))
