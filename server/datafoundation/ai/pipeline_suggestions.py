"""Deterministic phase-two quality candidates (10 §4.8), not accepted rules.

No model, data read, profile computation, SQL text from the model, persistence
or rule enabling. The caller must first authenticate the current full source
scope and provide real authorized profile facts. Every suggestion still needs
actual gateway trial and human approval; omitted sensitive/unknown data is not
fabricated as a quality finding.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from types import MappingProxyType
from typing import Literal
from uuid import UUID

from datafoundation.policy.decision import ColumnSpec

_COL = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_ID_TOKEN = re.compile(r"(?:^|_)(?:id|code|no)(?:_|$)")
_NUMERIC = frozenset({"TINYINT", "SMALLINT", "INTEGER", "BIGINT", "FLOAT", "DOUBLE"})
_TEMPORAL = frozenset({"DATE", "TIMESTAMP", "TIMESTAMPTZ"})
_MAX_COUNT = 2**63 - 1


class SuggestionInvalid(ValueError):
    def __init__(self) -> None:
        super().__init__("quality_rule_invalid")


def _count(raw: object) -> int:
    if type(raw) is not int or not 0 <= raw <= _MAX_COUNT:
        raise SuggestionInvalid()
    return raw


def _finite(raw: Decimal | None) -> Decimal | None:
    if raw is None:
        return None
    if type(raw) is not Decimal or not raw.is_finite():
        raise SuggestionInvalid()
    parts = raw.as_tuple()
    if (
        len(parts.digits) > 38
        or not isinstance(parts.exponent, int)
        or abs(parts.exponent) > 38
        or abs(raw) >= Decimal(10) ** 38
    ):
        raise SuggestionInvalid()
    return raw


@dataclass(frozen=True)
class ColumnProfile:
    column_id: UUID
    rows: int
    non_null: int
    minimum: Decimal | None = field(default=None, repr=False)
    maximum: Decimal | None = field(default=None, repr=False)
    p999: Decimal | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if (
            type(self.column_id) is not UUID
            or self.column_id.int == 0
            or _count(self.non_null) > _count(self.rows)
        ):
            raise SuggestionInvalid()
        smallest, largest, percentile = (
            _finite(self.minimum),
            _finite(self.maximum),
            _finite(self.p999),
        )
        if smallest is not None and largest is not None and smallest > largest:
            raise SuggestionInvalid()
        if percentile is not None and (
            smallest is None or largest is None or not smallest <= percentile <= largest
        ):
            raise SuggestionInvalid()


@dataclass(frozen=True)
class UniqueEvidence:
    columns: tuple[UUID, ...]
    total: int
    non_null: int
    distinct: int

    def __post_init__(self) -> None:
        if (
            not 1 <= len(self.columns) <= 16
            or len(set(self.columns)) != len(self.columns)
            or any(type(col) is not UUID or col.int == 0 for col in self.columns)
            or not _count(self.distinct) <= _count(self.non_null) <= _count(self.total)
        ):
            raise SuggestionInvalid()


@dataclass(frozen=True)
class QualityCandidate:
    kind: Literal["not_null", "unique", "range", "time_order"]
    column_ids: tuple[UUID, ...]
    # A typed intent only, not a validated persisted QualityRule. Decimal values
    # must later be encoded into typed literals by the actual quality worker.
    params: Mapping[str, object] = field(repr=False)
    evidence: str
    severity: Literal["warn"] = "warn"
    requires_trial: bool = True


def _candidate(
    kind: Literal["not_null", "unique", "range", "time_order"],
    ids: tuple[UUID, ...],
    params: dict[str, object],
    evidence: str,
) -> QualityCandidate:
    return QualityCandidate(kind, ids, MappingProxyType(params), evidence)


def recommend_quality(
    columns: Sequence[ColumnSpec],
    visible: frozenset[UUID],
    profiles: Mapping[UUID, ColumnProfile],
    *,
    declared_key_groups: frozenset[tuple[UUID, ...]] = frozenset(),
    unique_evidence: Sequence[UniqueEvidence] = (),
) -> tuple[QualityCandidate, ...]:
    """Suggest only bounded, currently evidenced metadata/profile rules.

    The initial subset intentionally does not include observed enum values,
    phone/email regex examples, foreign-key joins, or freshness/daily history
    until those real authorized aggregate profiles and trials exist. No hidden,
    secret or masked column is profiled into recommendations here.
    """
    if (
        len(columns) > 5000
        or len(profiles) > len(columns)
        or len(unique_evidence) > 200
        or len(declared_key_groups) > 200
    ):
        raise SuggestionInvalid()
    by_id: dict[UUID, ColumnSpec] = {}
    by_name: dict[str, ColumnSpec] = {}
    for col in columns:
        if col.id in by_id or col.name in by_name:
            raise SuggestionInvalid()
        by_id[col.id], by_name[col.name] = col, col
    if set(profiles) - by_id.keys() or any(id != facts.column_id for id, facts in profiles.items()):
        raise SuggestionInvalid()
    allowed = {
        id: col
        for id, col in by_id.items()
        if id in visible
        and not col.removed
        and col.sensitivity in ("public", "internal")
        and _COL.fullmatch(col.name)
        and not col.name.startswith("df_")
    }
    if any(
        type(group) is not tuple
        or not 1 <= len(group) <= 16
        or len(set(group)) != len(group)
        or any(type(id) is not UUID or id not in by_id for id in group)
        for group in declared_key_groups
    ):
        raise SuggestionInvalid()
    key_cols = {id for group in declared_key_groups for id in group if id in allowed}
    candidates: list[QualityCandidate] = []
    for id, col in sorted(allowed.items(), key=lambda item: item[1].name):
        facts = profiles.get(id)
        if facts is None or facts.rows == 0:
            continue
        if (
            facts.rows >= 1000
            and facts.non_null == facts.rows
            and (id in key_cols or col.semantic_type == "code" or _ID_TOKEN.search(col.name))
        ):
            candidates.append(
                _candidate("not_null", (id,), {"column": col.name}, "observed_no_nulls")
            )
        numeric = col.engine_type in _NUMERIC or re.fullmatch(
            r"DECIMAL\([0-9]{1,2},[0-9]{1,2}\)", col.engine_type
        )
        if (
            not numeric
            or facts.minimum is None
            or facts.maximum is None
            or facts.minimum < 0
            or facts.non_null == 0
        ):
            continue
        if col.semantic_type in {"money", "quantity", "duration"} and facts.p999 is not None:
            # Multiply precisely via Decimal, then validate representability.
            with localcontext() as ctx:
                ctx.prec = 80
                upper = facts.p999 * 3
            try:
                _finite(upper)
            except SuggestionInvalid:
                continue
            candidates.append(
                _candidate(
                    "range",
                    (id,),
                    {"column": col.name, "min": Decimal(0), "max": upper, "inclusive": True},
                    "observed_nonnegative",
                )
            )
        if col.semantic_type == "percent" and facts.maximum <= 100:
            upper = Decimal(1) if facts.maximum <= 1 else Decimal(100)
            candidates.append(
                _candidate(
                    "range",
                    (id,),
                    {"column": col.name, "min": Decimal(0), "max": upper, "inclusive": True},
                    "observed_percent_scale",
                )
            )
    evidence_seen: set[tuple[UUID, ...]] = set()
    for evidence in sorted(unique_evidence, key=lambda item: tuple(id.hex for id in item.columns)):
        if evidence.columns in evidence_seen:
            raise SuggestionInvalid()
        evidence_seen.add(evidence.columns)
        if (
            evidence.columns in declared_key_groups
            and set(evidence.columns) <= allowed.keys()
            and evidence.total >= 1
            and evidence.distinct == evidence.non_null == evidence.total
        ):
            candidates.append(
                _candidate(
                    "unique",
                    evidence.columns,
                    {"columns": tuple(allowed[id].name for id in evidence.columns)},
                    "observed_unique_declared_key",
                )
            )
    for col in sorted(allowed.values(), key=lambda item: item.name):
        if col.engine_type not in _TEMPORAL:
            continue
        name = col.name
        if name.endswith("_start"):
            end = name[:-6] + "_end"
        elif name.startswith("start_"):
            end = "end_" + name[6:]
        elif name == "reported_at":
            end = "finished_at"
        else:
            continue
        other = by_name.get(end)
        if other is None or other.id not in allowed or other.engine_type != col.engine_type:
            continue
        candidates.append(
            _candidate(
                "time_order",
                (col.id, other.id),
                {"start": col.name, "end": other.name},
                "typed_temporal_pair",
            )
        )
    # Deterministic bounded suggestions, never auto-enable any candidate.
    return tuple(candidates[:30])
