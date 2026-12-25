"""Quality result/threshold and current-snapshot gate (08 §10).

The source/lake adapter must compute complete, authorized counts in its real
read-only snapshot. This pure component does not evaluate any source query,
create an alert, persist sample keys or release a downstream job.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Literal
from uuid import UUID

RuleKind = Literal["not_null", "unique", "range", "enum", "freshness", "row_count", "custom_sql"]
Severity = Literal["warn", "block"]
ResultStatus = Literal["pass", "fail", "error"]
QualityStatus = Literal["ok", "warn", "failed", "unknown"]
_ROW = frozenset({"not_null", "unique", "range", "enum"})
_AGGREGATE = frozenset({"freshness", "row_count"})
_MAX_COUNT = 2**63 - 1


class QualityInvalid(ValueError):
    def __init__(self) -> None:
        super().__init__("quality_rule_invalid")


def _count(value: object) -> int:
    if type(value) is not int or not 0 <= value <= _MAX_COUNT:
        raise QualityInvalid()
    return value


@dataclass(frozen=True)
class Threshold:
    max_violations: int | None = None
    max_ratio: Decimal | None = None

    def __post_init__(self) -> None:
        if self.max_violations is not None and self.max_ratio is None:
            _count(self.max_violations)
            return
        if self.max_violations is None and type(self.max_ratio) is Decimal:
            value = self.max_ratio
            if value.is_finite() and Decimal(0) <= value <= Decimal(1):
                representation = value.as_tuple()
                if (
                    len(representation.digits) <= 38
                    and isinstance(representation.exponent, int)
                    and abs(representation.exponent) <= 38
                ):
                    return
        raise QualityInvalid()


def parse_threshold(raw: Mapping[str, object]) -> Threshold:
    if set(raw) == {"max_violations"}:
        return Threshold(max_violations=_count(raw["max_violations"]))
    if set(raw) == {"max_ratio"}:
        value = raw["max_ratio"]
        if type(value) not in (int, float, Decimal):
            raise QualityInvalid()
        try:
            result = Decimal(str(value))
        except InvalidOperation:
            raise QualityInvalid() from None
        return Threshold(max_ratio=result)
    raise QualityInvalid()


@dataclass(frozen=True)
class QualityResult:
    status: ResultStatus
    violations: int | None
    total: int | None
    ratio: float | None
    error_code: str = ""


_INVALID_RESULT = QualityResult("error", None, None, None, "quality_result_invalid")


def evaluate(kind: RuleKind, threshold: Threshold, row: Mapping[str, object]) -> QualityResult:
    """Classify an actual complete aggregate result, never a truncated sample.

    Missing total is only meaningful for custom_sql with an absolute threshold.
    A zero-row zero-violation result has ratio zero; an aggregate rule reporting
    one violation against an empty dataset can still fail absolute threshold,
    but cannot claim a finite row ratio. Invalid shapes are errors, not passes.
    """
    if kind not in _ROW | _AGGREGATE | {"custom_sql"} or set(row) not in (
        {"violations"},
        {"violations", "total"},
    ):
        return _INVALID_RESULT
    try:
        violations = _count(row["violations"])
        total = _count(row["total"]) if "total" in row else None
        if (
            kind != "custom_sql"
            and total is None
            or kind in _ROW
            and total is not None
            and violations > total
            or kind in _AGGREGATE
            and violations > 1
        ):
            return _INVALID_RESULT
        ratio = None
        if total is not None and violations <= total:
            ratio = violations / total if total else 0.0
        if threshold.max_violations is not None:
            failed = violations > threshold.max_violations
        elif threshold.max_ratio is not None and ratio is not None and total is not None:
            # Compare exact integer ratios; the displayed float is never used
            # to choose a pass at the threshold boundary.
            numerator, denominator = threshold.max_ratio.as_integer_ratio()
            failed = violations * denominator > total * numerator if total else False
        else:
            return _INVALID_RESULT
        return QualityResult("fail" if failed else "pass", violations, total, ratio)
    except QualityInvalid:
        return _INVALID_RESULT


@dataclass(frozen=True)
class RuleCheck:
    rule_id: UUID
    severity: Severity
    enabled: bool
    # This is the current eligible result for the same tenant/resource; the
    # future query must bind result/rule/dataset IDs and definition version.
    result: QualityResult | None
    after_write: bool = False
    snapshot_id: int | None = None


@dataclass(frozen=True)
class QualityGate:
    status: QualityStatus
    allow_downstream: bool


def summarize(checks: Sequence[RuleCheck], *, written_snapshot: int | None = None) -> QualityGate:
    """Current-snapshot quality summary and fail-closed downstream decision.

    A previous passing after-write rule cannot authorize a different snapshot.
    Missing blocking checks keep downstream unreleased, without claiming an
    actual rule failed. Warn failures never block. No sample data is returned.
    """
    if len(checks) > 5000 or (written_snapshot is not None and _count(written_snapshot) == 0):
        raise QualityInvalid()
    seen: set[UUID] = set()
    any_enabled = False
    all_pass = True
    warn_fail = False
    block_fail = False
    pending_block = False
    for check in checks:
        if (
            type(check.rule_id) is not UUID
            or check.rule_id.int == 0
            or check.rule_id in seen
            or check.severity not in ("warn", "block")
            or type(check.enabled) is not bool
            or type(check.after_write) is not bool
        ):
            raise QualityInvalid()
        seen.add(check.rule_id)
        if not check.enabled:
            continue
        any_enabled = True
        result = check.result
        if check.snapshot_id is not None and _count(check.snapshot_id) == 0:
            raise QualityInvalid()
        if check.after_write and (
            check.snapshot_id is None
            or written_snapshot is not None
            and check.snapshot_id != written_snapshot
        ):
            result = None
        if result is None:
            all_pass = False
            pending_block |= check.severity == "block"
            continue
        if result.status not in ("pass", "fail", "error"):
            raise QualityInvalid()
        if result.status != "error":
            try:
                violations = _count(result.violations)
                total = _count(result.total) if result.total is not None else None
                if result.ratio is not None and (
                    type(result.ratio) is not float
                    or not math.isfinite(result.ratio)
                    or total is None
                    or violations > total
                    or result.ratio != (violations / total if total else 0.0)
                ):
                    raise QualityInvalid()
                if result.error_code:
                    raise QualityInvalid()
            except QualityInvalid:
                # Incomplete or inconsistent persisted result never becomes a
                # passing block decision solely because its status says pass.
                result = _INVALID_RESULT
        all_pass &= result.status == "pass"
        if check.severity == "block":
            block_fail |= result.status in ("fail", "error")
        else:
            warn_fail |= result.status == "fail"
    allowed = not (block_fail or pending_block)
    if block_fail:
        return QualityGate("failed", False)
    if warn_fail:
        return QualityGate("warn", allowed)
    if any_enabled and all_pass:
        return QualityGate("ok", allowed)
    return QualityGate("unknown", allowed)
