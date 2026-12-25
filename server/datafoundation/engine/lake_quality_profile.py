"""Reserved pinned, read-only deterministic profile + actual candidate trials.

Only the previously admitted reviewed public/internal columns can appear in a
projection. Nothing returns raw rows, sample keys, current global quality
status, arbitrary statement output, or external-model context.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

import duckdb

from datafoundation.ai.pipeline_suggestions import (
    ColumnProfile,
    QualityCandidate,
    SuggestionInvalid,
    UniqueEvidence,
    recommend_quality,
)
from datafoundation.ai.quality_draft import DraftPlan, candidate_key, safe_numeric
from datafoundation.gateway.rewrite import CatalogEntry
from datafoundation.pipeline.quality_plan import compile_quality
from datafoundation.pipeline.quality_result import Threshold, evaluate

from .lake_quality import _native_identity, _witness
from .lake_sync_append import _ident

_TIMEOUT = 120
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class DraftTrials:
    binding_digest: str
    snapshot_id: int
    source_digest: str
    rules: tuple[dict[str, object], ...]
    checks: tuple[dict[str, object], ...]


def _decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    if type(value) is int:
        return Decimal(value)
    if type(value) is Decimal:
        return value
    raise SuggestionInvalid()


def _wire(candidate: QualityCandidate) -> dict[str, object] | None:
    if candidate.kind not in {"not_null", "range", "unique"}:
        return None  # custom temporal rule is not supported by actual fixed trial.
    out: dict[str, object] = {}
    for key, value in candidate.params.items():
        if type(value) is Decimal:
            if value == value.to_integral_value():
                out[key] = int(value)
            else:
                encoded = float(value)
                # Never round a suggested threshold during JSON conversion.
                if not math.isfinite(encoded) or Decimal(str(encoded)) != value:
                    return None
                out[key] = encoded
        elif type(value) is tuple:
            out[key] = list(value)
        elif type(value) in (str, bool, int):
            out[key] = value
        else:
            return None
    return out


def _profile(
    con: duckdb.DuckDBPyConnection, plan: DraftPlan, alias: str, expected_total: int | None
) -> tuple[dict[UUID, ColumnProfile], tuple[UniqueEvidence, ...], int]:
    columns = plan.dataset.columns
    names = {c.id: _ident(c.name) for c in columns}
    aggregate = ["count(*)"]
    for c in columns:
        name = names[c.id]
        aggregate.append(f"count({name})")
        if safe_numeric(c):
            aggregate.extend((f"min({name})", f"max({name})", f"quantile_disc({name},0.999)"))
    if plan.primary_key:
        if len(plan.primary_key) != 1 or plan.primary_key[0] not in names:
            raise SuggestionInvalid()
        aggregate.append(f"count(DISTINCT {names[plan.primary_key[0]]})")
    rows = con.execute(
        f'SELECT {", ".join(aggregate)} FROM temp.main."{alias}"'  # noqa: S608
    ).fetchmany(2)
    if len(rows) != 1 or len(rows[0]) != len(aggregate):
        raise SuggestionInvalid()
    values = rows[0]
    total = values[0]
    if type(total) is not int or (expected_total is not None and total != expected_total):
        raise SuggestionInvalid()
    index = 1
    profiles: dict[UUID, ColumnProfile] = {}
    for c in columns:
        nonnull = values[index]
        index += 1
        if safe_numeric(c):
            lo, hi, p999 = (_decimal(x) for x in values[index : index + 3])
            index += 3
        else:
            lo = hi = p999 = None
        profiles[c.id] = ColumnProfile(c.id, total, nonnull, lo, hi, p999)
    unique: tuple[UniqueEvidence, ...] = ()
    if plan.primary_key:
        col = plan.primary_key[0]
        unique = (UniqueEvidence(plan.primary_key, total, profiles[col].non_null, values[index]),)
    return profiles, unique, total


def _run(con: duckdb.DuckDBPyConnection, plan: DraftPlan) -> DraftTrials:
    target = plan.native.target
    pin = plan.snapshot_id
    if (
        type(pin) is not int
        or not 1 <= pin < 2**63
        or target.tenant_id != plan.tenant_id
        or target.dataset_id != plan.dataset.id
        or target.name != plan.dataset.name
        or not 1 <= len(plan.dataset.columns) <= 32
    ):
        raise SuggestionInvalid()
    _native_identity(con, target, pin)
    con.execute("BEGIN TRANSACTION")
    try:
        _native_identity(con, target, pin)
        source, witness_total = _witness(con, plan.native, pin)
        projection = ", ".join(_ident(c.name) for c in plan.dataset.columns)
        relation = f"lake.raw.{_ident(target.name)} AT (VERSION => {pin})"
        schema = con.execute(
            f"DESCRIBE SELECT {projection} FROM {relation}"  # noqa: S608
        ).fetchall()
        if [(r[0], r[1]) for r in schema] != [
            (c.name, c.engine_type) for c in plan.dataset.columns
        ]:
            raise SuggestionInvalid()
        alias = "snap_" + plan.dataset.id.hex
        # No star projection, including during the fixed compiler's security
        # rewrite: its CatalogEntry contains only this previously admitted subset.
        con.execute(
            f'CREATE TEMP VIEW "{alias}" AS SELECT {projection} FROM {relation}'  # noqa: S608
        )
        profiles, unique, count = _profile(con, plan, alias, witness_total)
        entries = recommend_quality(
            plan.dataset.columns,
            frozenset(profiles),
            profiles,
            declared_key_groups=frozenset({plan.primary_key}) if plan.primary_key else frozenset(),
            unique_evidence=unique,
        )
        rules: list[dict[str, object]] = []
        checks: list[dict[str, object]] = []
        for suggestion in entries:
            params = _wire(suggestion)
            if params is None or candidate_key(suggestion.kind, params) in plan.existing:
                continue
            if suggestion.kind not in ("not_null", "range", "unique"):
                continue
            rule = compile_quality(
                suggestion.kind,
                params,
                entry=CatalogEntry(plan.dataset, ("temp", "main", alias)),
                owner=plan.policy.principal,
                features=plan.features,
                grants=plan.policy.grants,
                now=plan.now,
                run_on="manual",
            )
            if rule.query.visible_relations or any(rule.query.output_masks):
                raise SuggestionInvalid()
            cursor = con.execute(rule.query.sql, dict(rule.query.parameters))
            if [c[0] for c in cursor.description or ()] != ["violations", "total"]:
                raise SuggestionInvalid()
            rows = cursor.fetchmany(2)
            if len(rows) != 1 or len(rows[0]) != 2:
                raise SuggestionInvalid()
            result = evaluate(
                rule.kind,
                Threshold(max_violations=0),
                {"violations": rows[0][0], "total": rows[0][1]},
            )
            if result.status == "error" or result.total != count or result.violations is None:
                raise SuggestionInvalid()
            rules.append(
                {
                    "dataset": f"raw.{plan.dataset.name}",
                    "type": suggestion.kind,
                    "params": params,
                    "severity": "warn",
                    "description": "确定性候选，需人工审核",
                    "source": "rule",
                }
            )
            checks.append(
                {
                    "index": len(rules) - 1,
                    "trial_status": result.status,
                    "violations": result.violations,
                    "total": count,
                    "pass_ratio": None if count == 0 else (count - result.violations) / count,
                    "review_required": True,
                }
            )
        _native_identity(con, target, pin)
        if _witness(con, plan.native, pin) != (source, witness_total):
            raise SuggestionInvalid()
        return DraftTrials(plan.digest, pin, source, tuple(rules), tuple(checks))
    finally:
        con.execute("ROLLBACK")


async def profile_and_trial(con: duckdb.DuckDBPyConnection, plan: DraftPlan) -> DraftTrials:
    """Keep reservation charged until actual native completion even on cancel."""
    task = asyncio.create_task(asyncio.to_thread(_run, con, plan))
    interrupted = False
    cancelled = False
    try:
        done, _ = await asyncio.wait({task}, timeout=_TIMEOUT)
        if done:
            try:
                return task.result()
            except Exception:
                raise SuggestionInvalid() from None
        interrupted = True
    except asyncio.CancelledError:
        interrupted = True
        cancelled = True
    finally:
        if interrupted:
            try:
                con.interrupt()
            except Exception:
                _LOG.warning("quality_profile_interrupt_unconfirmed")
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled = True
                except Exception:
                    break
            if task.done() and not task.cancelled():
                task.exception()
    if cancelled:
        raise asyncio.CancelledError()
    raise SuggestionInvalid()
