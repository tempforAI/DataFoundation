"""Reserved deterministic quality draft admission/terminal, no product registry.

An actual current owner web session, unrestricted query, scoped dataset manage,
manual job lease and persisted native identity/current completed sync are all
mandatory. Nothing in this module creates or enables a quality rule.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, cast
from uuid import UUID

from datafoundation.config import Role, Settings
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.service import _active
from datafoundation.engine.factory import EngineCleanupFailed, EngineUnavailable, SnapshotSpec
from datafoundation.engine.lake_mount import open_reserved_readonly_worker_lake
from datafoundation.gateway.rewrite import CatalogEntry
from datafoundation.jobs import queue
from datafoundation.pipeline.quality_binding import NativeQualityBinding, _native_binding
from datafoundation.pipeline.quality_plan import _template
from datafoundation.pipeline.quality_result import QualityInvalid, RuleKind
from datafoundation.policy.decision import ColumnRule, ColumnSpec, DatasetSpec, PolicyError, decide
from datafoundation.policy.model_guard import authorize_model_inputs
from datafoundation.policy.repository import Snapshot, load_snapshot_tx
from datafoundation.store import Database, Tx
from datafoundation.store.lake_prepare import LakePreparationError, prepare_local_lake
from datafoundation.tenancy.features import expand_features
from datafoundation.tenancy.principal import Principal

from .pipeline_suggestions import SuggestionInvalid

if TYPE_CHECKING:
    from datafoundation.engine.lake_quality_profile import DraftTrials

_SAFE = {"money", "quantity", "duration", "percent", "code", "level", "category"}
_NAME = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_NUMERIC = {"TINYINT", "SMALLINT", "INTEGER", "BIGINT"}
_DECIMAL = re.compile(r"DECIMAL\(([1-9]|[12][0-9]|3[0-8]),([0-9]|[12][0-9]|3[0-8])\)\Z")
_MAX_COLUMNS = 32
_MAX_EXISTING = 200


def safe_numeric(col: ColumnSpec) -> bool:
    decimal = _DECIMAL.fullmatch(col.engine_type)
    return col.semantic_type in {"money", "quantity", "duration", "percent"} and (
        col.engine_type in _NUMERIC or (decimal is not None and int(decimal[2]) <= int(decimal[1]))
    )


def _safe_type(col: ColumnSpec) -> bool:
    return col.engine_type == "VARCHAR" or col.engine_type in _NUMERIC or safe_numeric(col)


@dataclass(frozen=True)
class DraftPlan:
    tenant_id: UUID
    owner_id: UUID
    draft_id: UUID
    job_id: UUID
    digest: str
    snapshot_id: int
    dataset: DatasetSpec = field(repr=False)
    policy: Snapshot = field(repr=False)
    features: frozenset[str] = field(repr=False)
    now: datetime
    native: NativeQualityBinding = field(repr=False)
    primary_key: tuple[UUID, ...]
    existing: frozenset[str] = field(repr=False)


def _object(raw: object) -> dict[str, object]:
    try:
        doc = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        raise SuggestionInvalid() from None
    if not isinstance(doc, dict) or not all(isinstance(k, str) for k in doc):
        raise SuggestionInvalid()
    return dict(doc)


def _uuid(raw: object) -> UUID:
    if type(raw) is not str:
        raise SuggestionInvalid()
    try:
        result = UUID(raw)
    except ValueError:
        raise SuggestionInvalid() from None
    if result.int == 0 or str(result) != raw:
        raise SuggestionInvalid()
    return result


def _same(doc: dict[str, object], want: dict[str, object]) -> bool:
    return doc == want and all(type(doc[key]) is type(value) for key, value in want.items())


def candidate_key(kind: str, params: dict[str, object]) -> str:
    return json.dumps([kind, params], sort_keys=True, separators=(",", ":"), allow_nan=False)


def _content_digest(content: Mapping[str, object], trials: object) -> str:
    return hashlib.sha256(
        json.dumps(
            [content, trials], sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def _validate_terminal(
    draft: UUID,
    pin: int,
    binding: str,
    dataset: DatasetSpec,
    job_result: object,
    content_raw: object,
    checks_raw: object,
) -> None:
    """Reject incomplete/altered/legacy payloads without disclosing their values."""
    result, content, checks = _object(job_result), _object(content_raw), _object(checks_raw)
    rules, trials = content.get("rules"), checks.get("trials")
    if (
        set(content) != {"rules"}
        or set(checks)
        != {
            "review_required",
            "binding_sha256",
            "source_identity_sha256",
            "snapshot_id",
            "trials",
            "content_sha256",
        }
        or type(rules) is not list
        or len(rules) > 30
        or type(trials) is not list
        or len(trials) != len(rules)
        or not _same(result, {"draft_id": str(draft), "rules": len(rules)})
        or checks.get("review_required") is not True
        or type(checks.get("snapshot_id")) is not int
        or checks["snapshot_id"] != pin
        or checks.get("binding_sha256") != binding
        or not isinstance(checks.get("source_identity_sha256"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", str(checks["source_identity_sha256"]))
        or checks.get("content_sha256") != _content_digest(content, trials)
    ):
        raise SuggestionInvalid()
    for index, (rule, trial) in enumerate(zip(rules, trials, strict=True)):
        if (
            type(rule) is not dict
            or type(trial) is not dict
            or set(rule) != {"dataset", "type", "params", "severity", "description", "source"}
            or set(trial)
            != {"index", "trial_status", "violations", "total", "pass_ratio", "review_required"}
            or rule.get("dataset") != f"{dataset.space}.{dataset.name}"
            or rule.get("description") != "确定性候选，需人工审核"
            or rule.get("source") != "rule"
            or rule.get("severity") != "warn"
            or rule.get("type") not in {"not_null", "unique", "range"}
            or not isinstance(rule.get("params"), dict)
            or trial.get("review_required") is not True
            or type(trial.get("index")) is not int
            or trial["index"] != index
            or trial.get("trial_status") not in {"pass", "fail"}
            or type(trial.get("violations")) is not int
            or type(trial.get("total")) is not int
            or not 0 <= trial["violations"] <= trial["total"]
        ):
            raise SuggestionInvalid()
        count, bad = trial["total"], trial["violations"]
        ratio = trial["pass_ratio"]
        if (
            trial["trial_status"] != ("pass" if bad == 0 else "fail")
            or (count == 0 and ratio is not None)
            or (count > 0 and (type(ratio) not in (int, float) or ratio != (count - bad) / count))
        ):
            raise SuggestionInvalid()
        # Only fixed supported templates over the current reviewed subset.
        # Arbitrary SQL remains excluded even if forged stored content is shaped.
        _template(
            cast(RuleKind, rule["type"]),
            rule["params"],
            CatalogEntry(dataset, ("temp", "main", f"snap_{dataset.id.hex}")),
        )


async def _prepare(tx: Tx, job: queue.Job, *, reader: Principal | None = None) -> DraftPlan:
    if job.kind != "ai_quality_suggest" or job.target_id is None or job.exhausted:
        raise SuggestionInvalid()
    session = _uuid(job.payload.get("session_id"))
    draft = _uuid(job.payload.get("draft_id"))
    tenant = await tx.fetchrow(
        "SELECT status,lake_enabled FROM df.tenants WHERE id=$1 FOR SHARE", job.tenant_id
    )
    if tenant is None or tenant["status"] != "active" or tenant["lake_enabled"] is not True:
        raise SuggestionInvalid()
    if reader is not None:
        if reader.tenant_id != job.tenant_id:
            raise SuggestionInvalid()
        await _active(tx, reader)
        owner = reader.user_id
        # Original claim and owner remain bound in the digest; a different,
        # currently valid session of the same owner may perform this private
        # metadata verification. It does not renew the completed job.
        if not await tx.fetchval(
            """SELECT EXISTS(SELECT 1 FROM df.web_sessions
                 WHERE tenant_id=$1 AND id=$2 AND user_id=$3)""",
            job.tenant_id,
            session,
            owner,
        ):
            raise SuggestionInvalid()
    else:
        session_row = await tx.fetchrow(
            """SELECT s.user_id FROM df.web_sessions s JOIN df.org_members m
                 ON m.tenant_id=s.tenant_id AND m.id=s.user_id
                WHERE s.tenant_id=$1 AND s.id=$2 AND m.status='active'
                  AND s.ended_at IS NULL AND s.idle_expires_at>clock_timestamp()
                  AND s.absolute_expires_at>clock_timestamp()""",
            job.tenant_id,
            session,
        )
        if session_row is None:
            raise SuggestionInvalid()
        owner = session_row["user_id"]
    try:
        policy = await load_snapshot_tx(
            tx, job.tenant_id, owner, "web", dataset_ids=frozenset({job.target_id})
        )
    except PolicyError:
        raise SuggestionInvalid() from None
    ds = next((d for d in policy.datasets if d.id == job.target_id), None)
    if ds is None or ds.kind != "lake" or ds.space != "raw":
        raise SuggestionInvalid()
    data = await tx.fetchrow(
        """SELECT kind,storage,origin,name,space,physical::text,updated_at,last_snapshot_id,
                  primary_key,required_filters,schema_drift,upstream_deleted
             FROM df.datasets WHERE tenant_id=$1 AND id=$2 FOR SHARE""",
        job.tenant_id,
        ds.id,
    )
    if (
        data is None
        or data["kind"] != "lake"
        or data["storage"] != "ducklake"
        or data["origin"] != "sync"
        or data["name"] != ds.name
        or data["space"] != ds.space
        or data["schema_drift"] is not None
        or data["upstream_deleted"]
        or data["required_filters"]
        or type(data["last_snapshot_id"]) is not int
        or data["last_snapshot_id"] <= 0
    ):
        raise SuggestionInvalid()
    pin = data["last_snapshot_id"]
    now: datetime = await tx.fetchval("SELECT clock_timestamp()")
    features_rows = await tx.fetch("SELECT role_key,features FROM df.feature_grants")
    roles = policy.principal.roles | {policy.principal.account_role}
    features = expand_features(
        policy.principal.account_role,
        (f for r in features_rows if r["role_key"] in roles for f in r["features"]),
        (f for r in features_rows for f in r["features"]),
    )
    if reader is not None:
        features = frozenset(f for f in features if reader.has(f))
    if (
        "df.pipeline.manage" not in features
        or not decide(policy.principal, ds, "manage", policy.grants, now).allowed
    ):
        raise SuggestionInvalid()
    flags = await tx.fetch(
        """SELECT id,updated_at,sensitivity_pending,sensitivity_auto_raised,suspected_credential,
                  is_system,deprecated,removed_at,mask_fn
             FROM df.dataset_columns WHERE tenant_id=$1 AND dataset_id=$2
            ORDER BY id LIMIT 5001""",
        job.tenant_id,
        ds.id,
    )
    if len(flags) > 5000 or {row["id"] for row in flags} != {c.id for c in ds.columns}:
        raise SuggestionInvalid()
    query = decide(policy.principal, ds, "query", policy.grants, now)
    current_flags = {f["id"]: f for f in flags}
    eligible: list[ColumnSpec] = []
    for col in ds.columns:
        f = current_flags[col.id]
        if (
            col.sensitivity in {"public", "internal"}
            and col.semantic_type in _SAFE
            and col.physical == col.name
            and _NAME.fullmatch(col.name)
            and not col.name.startswith("df_")
            and not col.removed
            and all(
                f[k] is False
                for k in (
                    "sensitivity_pending",
                    "sensitivity_auto_raised",
                    "suspected_credential",
                    "is_system",
                    "deprecated",
                )
            )
            and f["removed_at"] is None
            and f["mask_fn"] is None
            and col.mask_fn is None
            and query.cols.get(col.id) == ColumnRule.VISIBLE
            and _safe_type(col)
        ):
            eligible.append(replace(col, id=UUID(str(col.id))))
    if not 1 <= len(eligible) <= _MAX_COLUMNS:
        raise SuggestionInvalid()
    chosen = tuple(sorted(eligible, key=lambda c: c.name))
    try:
        authorize_model_inputs(
            policy.principal,
            {ds.id: ds},
            {ds.id: frozenset(c.id for c in chosen)},
            policy.grants,
            now,
        )
    except PolicyError:
        raise SuggestionInvalid() from None
    # The actual rewritten trial will see this subset only; it cannot project
    # an otherwise owner-visible secret/pending column. A row predicate that
    # can't be compiled on the subset is a conservative refusal.
    restricted = replace(ds, columns=chosen)
    key = tuple(c.id for c in chosen if list(data["primary_key"]) == [c.name])
    native = await _native_binding(tx, ds, data["physical"], data["origin"], pin)
    if native is None:
        raise SuggestionInvalid()
    safe_input = {
        "dataset_id": str(ds.id),
        "dataset_updated_at": data["updated_at"].isoformat(),
        "snapshot_id": pin,
        "policy_version": policy.principal.policy_version,
        "org_authz_version": policy.principal.authz_version,
    }
    want_payload = {**safe_input, "session_id": str(session), "draft_id": str(draft)}
    if reader is None:
        actual = await tx.fetchrow(
            """SELECT payload::text,requested_by FROM df.df_jobs
                WHERE tenant_id=$1 AND id=$2 AND kind='ai_quality_suggest' AND target_id=$3
                  AND status='running' AND attempts=$4 AND locked_by=$5
                  AND locked_until>=clock_timestamp() FOR UPDATE""",
            job.tenant_id,
            job.id,
            ds.id,
            job.attempts,
            job.locked_by,
        )
        draft_row = await tx.fetchrow(
            """SELECT input::text FROM df.ai_drafts
                WHERE tenant_id=$1 AND id=$2 AND owner_id=$3 AND kind='quality_rules'
                  AND status='running' AND job_id=$4 AND content IS NULL
                  AND expires_at>clock_timestamp() FOR UPDATE""",
            job.tenant_id,
            draft,
            owner,
            job.id,
        )
    else:
        actual = await tx.fetchrow(
            """SELECT payload::text,requested_by,result::text FROM df.df_jobs
                WHERE tenant_id=$1 AND id=$2 AND kind='ai_quality_suggest' AND target_id=$3
                  AND status='done' AND attempts=$4 AND locked_by=$5 AND locked_by<>''
                  AND locked_until IS NULL AND finished_at IS NOT NULL FOR SHARE""",
            job.tenant_id,
            job.id,
            ds.id,
            job.attempts,
            job.locked_by,
        )
        draft_row = await tx.fetchrow(
            """SELECT input::text,content::text,checks::text FROM df.ai_drafts
                WHERE tenant_id=$1 AND id=$2 AND owner_id=$3 AND kind='quality_rules'
                  AND status='pending' AND job_id=$4 AND content IS NOT NULL
                  AND expires_at>clock_timestamp() FOR SHARE""",
            job.tenant_id,
            draft,
            owner,
            job.id,
        )
    if (
        actual is None
        or actual["requested_by"] != owner
        or draft_row is None
        or not _same(dict(job.payload), want_payload)
        or not _same(_object(actual["payload"]), want_payload)
        or not _same(_object(draft_row["input"]), safe_input)
    ):
        raise SuggestionInvalid()
    # Existing rule definitions are only used for duplicate suppression.
    # Never copy their payloads into the new draft or read their quality results.
    rows = await tx.fetch(
        """SELECT id,type,params::text,updated_at FROM df.quality_rules
            WHERE tenant_id=$1 AND dataset_id=$2
              AND ((type IN ('not_null','range') AND params->>'column'=ANY($3::text[]))
                OR (type='unique' AND jsonb_typeof(params->'columns')='array'
                    AND params->'columns' <@ to_jsonb($3::text[]))) ORDER BY id LIMIT $4""",
        job.tenant_id,
        ds.id,
        [c.name for c in chosen],
        _MAX_EXISTING + 1,
    )
    if len(rows) > _MAX_EXISTING:
        raise SuggestionInvalid()
    existing = frozenset(candidate_key(r["type"], _object(r["params"])) for r in rows)
    digest = hashlib.sha256(
        json.dumps(
            [
                want_payload,
                str(owner),
                str(native.sync_id),
                str(native.run_id),
                native.mode,
                native.sync_updated_at.isoformat(),
                native.run_finished_at.isoformat(),
                data["physical"],
                [str(i) for i in key],
                [
                    [
                        str(c.id),
                        c.name,
                        c.engine_type,
                        c.sensitivity,
                        c.semantic_type,
                        current_flags[c.id]["updated_at"].isoformat(),
                    ]
                    for c in chosen
                ],
                [[str(r["id"]), r["type"], r["params"], r["updated_at"].isoformat()] for r in rows],
            ],
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()
    if reader is not None:
        if actual is None or draft_row is None:
            raise SuggestionInvalid()
        _validate_terminal(
            draft,
            pin,
            digest,
            restricted,
            actual["result"],
            draft_row["content"],
            draft_row["checks"],
        )
    return DraftPlan(
        job.tenant_id,
        owner,
        draft,
        job.id,
        digest,
        pin,
        restricted,
        policy,
        features,
        now,
        native,
        key,
        existing,
    )


async def prepare_quality_draft(db: Database, job: queue.Job) -> DraftPlan:
    async with db.in_tenant(job.tenant_id) as tx:
        try:
            return await _prepare(tx, job)
        except (QualityInvalid, PolicyError):
            raise SuggestionInvalid() from None


@dataclass(frozen=True)
class DraftReadProof:
    plan: DraftPlan = field(repr=False)
    source_identity_sha256: str = field(repr=False)
    content_sha256: str = field(repr=False)


async def verify_quality_draft_metadata(
    db: Database, reader: Principal, draft: UUID
) -> DraftReadProof:
    """Private owner-only terminal binding proof, not a draft content API.

    A stored active lake label/current metadata is not actual activation or
    fresh native snapshot proof. Callers must separately prove product
    activation and reattest the real source identity/pin, then recheck this
    binding immediately before any future content response. No route or
    accept operation may use this metadata proof alone.
    """
    try:
        async with db.in_tenant(reader.tenant_id, isolation="repeatable_read") as tx:
            await _active(tx, reader)
            row = await tx.fetchrow(
                """SELECT j.id,j.tenant_id,j.kind,j.target_id,j.payload::text,
                          j.attempts,j.max_attempts,j.locked_by
                     FROM df.ai_drafts d JOIN df.df_jobs j
                       ON j.tenant_id=d.tenant_id AND j.id=d.job_id
                    WHERE d.tenant_id=$1 AND d.id=$2 AND d.owner_id=$3 AND d.kind='quality_rules'
                      AND d.status='pending' AND d.expires_at>clock_timestamp()
                      AND j.kind='ai_quality_suggest' AND j.requested_by=$3 AND j.status='done'
                      AND j.locked_until IS NULL AND j.finished_at IS NOT NULL AND j.attempts>0
                      AND j.locked_by<>''""",
                reader.tenant_id,
                draft,
                reader.user_id,
            )
            if row is None:
                raise SuggestionInvalid()
            job = queue.Job(
                row["id"],
                row["tenant_id"],
                row["kind"],
                row["target_id"],
                _object(row["payload"]),
                row["attempts"],
                row["max_attempts"],
                row["locked_by"],
            )
            if _uuid(job.payload.get("draft_id")) != draft:
                raise SuggestionInvalid()
            plan = await _prepare(tx, job, reader=reader)
            checks = _object(
                await tx.fetchval(
                    """SELECT checks::text FROM df.ai_drafts WHERE tenant_id=$1 AND id=$2
                   AND owner_id=$3 AND kind='quality_rules' AND job_id=$4""",
                    reader.tenant_id,
                    draft,
                    reader.user_id,
                    job.id,
                )
            )
            source, content = checks.get("source_identity_sha256"), checks.get("content_sha256")
            if not isinstance(source, str) or not isinstance(content, str):
                raise SuggestionInvalid()
            return DraftReadProof(plan, source, content)
    except (QualityInvalid, PolicyError, SourceConflict, SuggestionInvalid, ValueError, TypeError):
        # Same private refusal for absent, foreign, wrong kind, expired,
        # revoked, and stale binding. A future route maps it to ai_job_not_found.
        raise SuggestionInvalid() from None


async def run_reserved_quality_draft(
    db: Database, settings: Settings, spec: SnapshotSpec, job: queue.Job
) -> UUID:
    """Only actual reserved synthetic component; not installed in registry."""
    # Local import keeps the native adapter dependent on the admission type
    # without a package initialization cycle.
    from datafoundation.engine.lake_quality_profile import profile_and_trial

    if (
        type(spec) is not SnapshotSpec
        or settings.role is not Role.WORKER
        or settings.tier != 2
        or spec.role != "worker"
        or spec.tenant_id != job.tenant_id
        or spec.job_id != job.id
    ):
        raise SuggestionInvalid()
    before = await prepare_quality_draft(db, job)
    outcome = None
    try:
        prepared = await prepare_local_lake(
            db, settings, job.tenant_id, intent="open", reserved_native_test=True
        )
        async with open_reserved_readonly_worker_lake(spec, prepared) as con:
            outcome = await profile_and_trial(con, before)
    except EngineCleanupFailed:
        # An unconfirmed close remains quarantined, never a terminal success.
        raise
    except (SuggestionInvalid, QualityInvalid, EngineUnavailable, LakePreparationError):
        # Only an unavailable error is eligible; no untrialed candidate is saved.
        outcome = None
    return await _finish_draft(db, job, before, outcome)


async def _finish_draft(
    db: Database, job: queue.Job, before: DraftPlan, outcome: DraftTrials | None
) -> UUID:
    """Internal terminal boundary after actual native close (or clean refusal)."""
    async with db.in_tenant(job.tenant_id) as tx:
        current = await _prepare(tx, job)
        if (
            current.digest != before.digest
            or current.dataset != before.dataset
            or current.native != before.native
        ):
            raise SuggestionInvalid()
        if outcome is None:
            saved = await tx.fetchval(
                """UPDATE df.ai_drafts SET status='failed',error_code='quality_source_unavailable'
                   WHERE tenant_id=$1 AND id=$2 AND owner_id=$3 AND job_id=$4
                     AND status='running' AND content IS NULL RETURNING id""",
                current.tenant_id,
                current.draft_id,
                current.owner_id,
                job.id,
            )
            if saved != current.draft_id or not await queue.finish(
                tx, job, "failed", error="quality_source_unavailable"
            ):
                raise SuggestionInvalid()
            return current.draft_id
        if outcome.binding_digest != current.digest or outcome.snapshot_id != current.snapshot_id:
            raise SuggestionInvalid()
        content = {"rules": list(outcome.rules)}
        checks = {
            "review_required": True,
            "binding_sha256": outcome.binding_digest,
            "source_identity_sha256": outcome.source_digest,
            "snapshot_id": outcome.snapshot_id,
            "trials": list(outcome.checks),
            "content_sha256": _content_digest(content, list(outcome.checks)),
        }
        saved = await tx.fetchval(
            """UPDATE df.ai_drafts SET status='pending',content=$5::jsonb,checks=$6::jsonb,
                      provider='',model='',degraded_reason='deterministic_only'
               WHERE tenant_id=$1 AND id=$2 AND owner_id=$3 AND job_id=$4
                 AND status='running' AND content IS NULL AND expires_at>clock_timestamp()
               RETURNING id""",
            current.tenant_id,
            current.draft_id,
            current.owner_id,
            job.id,
            json.dumps(content, allow_nan=False),
            json.dumps(checks, allow_nan=False),
        )
        if saved != current.draft_id or not await queue.finish(
            tx, job, "done", result={"draft_id": str(saved), "rules": len(outcome.rules)}
        ):
            raise SuggestionInvalid()
        # No acceptance, no rule/result creation, no quality status update.
        return current.draft_id
