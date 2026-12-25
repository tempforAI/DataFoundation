"""Fixed quality-query templates using the actual gateway (08 §10.1–10.2).

Initial supported subset only: not_null, unique, numeric range, text enum,
static row_count. No user/custom SQL, guessed freshness/calendar, native
snapshot selection, task registration or execution. Full source row access,
all referenced columns unmasked and actual current authority are mandatory.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Literal

from sqlglot import exp

from datafoundation.gateway.rewrite import CatalogEntry, GatewayError, Rewritten, rewrite
from datafoundation.pipeline.quality_result import QualityInvalid, RuleKind
from datafoundation.policy.decision import ColumnSpec, Grant, PolicyError, PolicyPrincipal
from datafoundation.policy.model_guard import authorize_model_inputs

_KEY = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_NUMERIC = frozenset({"TINYINT", "SMALLINT", "INTEGER", "BIGINT", "FLOAT", "DOUBLE"})
_DECIMAL = re.compile(r"DECIMAL\(([1-9]|[12][0-9]|3[0-8]),([0-9]|[12][0-9]|3[0-8])\)\Z")
_SUPPORTED = frozenset({"not_null", "unique", "range", "enum", "row_count"})


@dataclass(frozen=True)
class QualityPlan:
    kind: RuleKind
    query: Rewritten = field(repr=False)
    # Source snapshot pin and after-write scheduling are deliberately not
    # inferred from this AST. The future worker must verify these separately.


def _numeric(value: object) -> tuple[Decimal, exp.Expression]:
    if type(value) not in (int, float, Decimal):
        raise QualityInvalid()
    try:
        n = Decimal(str(value))
        rep = n.as_tuple()
        exponent = rep.exponent
        if (
            not n.is_finite()
            or len(rep.digits) > 38
            or not isinstance(exponent, int)
            or abs(exponent) > 38
            or abs(n) >= Decimal(10) ** 38
        ):
            raise QualityInvalid()
        return n, exp.Literal.number(format(n, "f"))
    except (ValueError, InvalidOperation, OverflowError):
        raise QualityInvalid() from None


def _count() -> exp.Count:
    return exp.Count(this=exp.Star())


def _filtered(condition: exp.Expression) -> exp.Filter:
    return exp.Filter(this=_count(), expression=exp.Where(this=condition))


def _table(entry: CatalogEntry) -> exp.Table:
    dataset = entry.dataset
    if not _KEY.fullmatch(dataset.space) or not _KEY.fullmatch(dataset.name):
        raise QualityInvalid()
    return exp.Table(this=exp.to_identifier(dataset.name), db=exp.to_identifier(dataset.space))


def _column(raw: object, entry: CatalogEntry) -> ColumnSpec:
    if not isinstance(raw, str) or not _KEY.fullmatch(raw) or raw.startswith("df_"):
        raise QualityInvalid()
    found = [c for c in entry.dataset.columns if c.name == raw and not c.removed]
    if len(found) != 1:
        raise QualityInvalid()
    return found[0]


def _disjunction(terms: list[exp.Expression]) -> exp.Expression:
    if not terms:
        raise QualityInvalid()
    condition = terms[0]
    for term in terms[1:]:
        condition = exp.Or(this=condition, expression=term)
    return condition


def _aggregate(plan: exp.Expression, entry: CatalogEntry) -> exp.Select:
    return exp.select(plan.as_("violations"), _count().as_("total")).from_(_table(entry))


def _template(
    kind: RuleKind, params: Mapping[str, object], entry: CatalogEntry
) -> tuple[exp.Select, tuple[ColumnSpec, ...]]:
    if kind == "not_null" and set(params) == {"column"}:
        col = _column(params["column"], entry)
        return _aggregate(
            _filtered(exp.Is(this=exp.column(col.name), expression=exp.Null())), entry
        ), (col,)
    if kind == "unique" and set(params) == {"columns"}:
        values = params["columns"]
        if type(values) is not list or not 1 <= len(values) <= 16:
            raise QualityInvalid()
        cols = tuple(_column(name, entry) for name in values)
        if len({c.id for c in cols}) != len(cols):
            raise QualityInvalid()
        groups = (
            exp.select(_count().as_("n"))
            .from_(_table(entry))
            .group_by(*(exp.column(c.name) for c in cols))
        )
        n = exp.column("n", table="groups")
        violations = exp.Coalesce(
            this=exp.Sum(this=exp.Sub(this=n.copy(), expression=exp.Literal.number(1))),
            expressions=[exp.Literal.number(0)],
        )
        total = exp.Coalesce(this=exp.Sum(this=n.copy()), expressions=[exp.Literal.number(0)])
        return exp.select(violations.as_("violations"), total.as_("total")).from_(
            groups.subquery("groups")
        ), cols
    if kind == "range" and {"column"} <= set(params) <= {"column", "min", "max", "inclusive"}:
        col = _column(params["column"], entry)
        dec = _DECIMAL.fullmatch(col.engine_type)
        if col.engine_type not in _NUMERIC and (dec is None or int(dec[2]) > int(dec[1])):
            raise QualityInvalid()
        inclusive = params.get("inclusive", True)
        if type(inclusive) is not bool:
            raise QualityInvalid()
        bounds: list[exp.Expression] = []
        lo: Decimal | None = None
        hi: Decimal | None = None
        if "min" in params:
            lo, expression = _numeric(params["min"])
            bounds.append(
                (exp.LT if inclusive else exp.LTE)(this=exp.column(col.name), expression=expression)
            )
        if "max" in params:
            hi, expression = _numeric(params["max"])
            bounds.append(
                (exp.GT if inclusive else exp.GTE)(this=exp.column(col.name), expression=expression)
            )
        if lo is not None and hi is not None and lo > hi:
            raise QualityInvalid()
        condition = exp.And(
            this=exp.Not(this=exp.Is(this=exp.column(col.name), expression=exp.Null())),
            expression=exp.Paren(this=_disjunction(bounds)),
        )
        return _aggregate(_filtered(condition), entry), (col,)
    if kind == "enum" and set(params) == {"column", "values"}:
        col = _column(params["column"], entry)
        values = params["values"]
        if (
            col.engine_type != "VARCHAR"
            or type(values) is not list
            or not 1 <= len(values) <= 500
            or any(
                not isinstance(value, str) or len(value) > 256 or "\x00" in value
                for value in values
            )
            or len(set(values)) != len(values)
        ):
            raise QualityInvalid()
        condition = exp.And(
            this=exp.Not(this=exp.Is(this=exp.column(col.name), expression=exp.Null())),
            expression=exp.Not(
                this=exp.In(
                    this=exp.column(col.name), expressions=[exp.Literal.string(v) for v in values]
                )
            ),
        )
        return _aggregate(_filtered(condition), entry), (col,)
    if kind == "row_count" and set(params) and set(params) <= {"min", "max"}:
        terms: list[exp.Expression] = []
        for key, op in (("min", exp.LT), ("max", exp.GT)):
            if key not in params:
                continue
            raw = params[key]
            if type(raw) is not int or not 0 <= raw < 2**63:
                raise QualityInvalid()
            terms.append(op(this=_count(), expression=exp.Literal.number(raw)))
        if (
            "min" in params
            and "max" in params
            and int(str(params["min"])) > int(str(params["max"]))
        ):
            raise QualityInvalid()
        violation = exp.Case(
            ifs=[exp.If(this=_disjunction(terms), true=exp.Literal.number(1))],
            default=exp.Literal.number(0),
        )
        return _aggregate(violation, entry), ()
    raise QualityInvalid()


def compile_quality(
    kind: RuleKind,
    params: Mapping[str, object],
    *,
    entry: CatalogEntry,
    owner: PolicyPrincipal,
    features: frozenset[str],
    grants: tuple[Grant, ...],
    now: datetime,
    run_on: Literal["manual", "cron", "after_write"],
) -> QualityPlan:
    dataset = entry.dataset
    # This is execution-plan analysis, not rule creation. The future create/
    # update/delete route additionally requires actual dataset manage.
    if (
        kind not in _SUPPORTED
        or dataset.kind not in ("lake", "federated")
        or dataset.tenant_id != owner.tenant_id
        or "df.pipeline.manage" not in features
        or owner.kind != "member"
        or owner.user_id is None
        or now.utcoffset() is None
        or run_on not in ("manual", "cron", "after_write")
        or run_on == "after_write"
        and dataset.kind != "lake"
    ):
        raise QualityInvalid()
    tree, refs = _template(kind, params, entry)
    try:
        authorize_model_inputs(
            owner, {dataset.id: dataset}, {dataset.id: frozenset(c.id for c in refs)}, grants, now
        )
        key = f"{dataset.space}.{dataset.name}"
        query = rewrite(
            tree.sql(dialect="duckdb", identify=True, comments=False),
            {key: entry},
            owner,
            grants,
            now,
            purpose="query",
            max_rows=1,
        )
        if query.datasets != (key,) or any(query.output_masks):
            raise QualityInvalid()
    except (GatewayError, PolicyError, UnicodeError):
        raise QualityInvalid() from None
    return QualityPlan(kind, query)
