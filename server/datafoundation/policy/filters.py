"""Bounded JSON filters compiled only through SQLGlot constructors."""

from __future__ import annotations

from calendar import monthrange
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import cast
from zoneinfo import ZoneInfo

from sqlglot import exp

from datafoundation.policy.decision import (
    ColumnSpec,
    DatasetSpec,
    PolicyError,
    PolicyPrincipal,
    VisibleRelation,
    VisibleSet,
)


class MissingValue(Exception):
    pass


class FilterCompiler:
    def __init__(
        self,
        p: PolicyPrincipal,
        ds: DatasetSpec,
        now: datetime,
        visible: Mapping[tuple[str, str], VisibleSet],
    ) -> None:
        self.p, self.ds, self.now, self.visible = p, ds, now, visible
        self.relations: list[VisibleRelation] = []
        self.nodes = 0
        self.inherits = 0
        self.hidden: set[str] = set()

    def compile(self, node: object) -> tuple[exp.Expression, frozenset[str]]:
        self.nodes = self.inherits = 0
        self.hidden = set()
        start = len(self.relations)
        if node is None:
            return exp.true(), frozenset()
        try:
            result = self._node(node, 1)
        except MissingValue:
            del self.relations[start:]
            return exp.false(), frozenset(
                c.object_property for c in self.ds.columns if c.object_property is not None
            )
        return result, frozenset(self.hidden)

    def _node(self, node: object, depth: int) -> exp.Expression:
        self.nodes += 1
        if depth > 6 or self.nodes > 50 or not isinstance(node, dict):
            raise PolicyError("invalid filter complexity")
        if set(node) in ({"all"}, {"any"}):
            key = next(iter(node))
            children = node[key]
            if not isinstance(children, list) or not 1 <= len(children) <= 20:
                raise PolicyError("bad filter group")
            expressions = [self._node(c, depth + 1) for c in children]
            return cast(exp.Expression, (exp.and_ if key == "all" else exp.or_)(*expressions))
        if set(node) == {"not"}:
            return exp.Not(this=exp.Paren(this=self._node(node["not"], depth + 1)))
        if set(node) == {"inherit_object"}:
            return self._inherit(node["inherit_object"])
        if set(node) not in ({"col", "op"}, {"col", "op", "value"}):
            raise PolicyError("invalid filter shape")
        column = self._column(node["col"])
        if column.removed:
            raise MissingValue
        ref = exp.column(column.physical, table="__src", quoted=True)
        op = node["op"]
        if not isinstance(op, str):
            raise PolicyError("invalid operator")
        family = _family(column.engine_type)
        if op in {"is_null", "not_null"}:
            if "value" in node:
                raise PolicyError("null test takes no value")
            result: exp.Expression = exp.Is(this=ref, expression=exp.Null())
            return exp.Not(this=result) if op == "not_null" else result
        if "value" not in node:
            raise PolicyError("missing filter value")
        value = self._resolve(node["value"])
        if op in {"eq", "ne", "gt", "gte", "lt", "lte"}:
            if op not in {"eq", "ne"} and family == "bool":
                raise PolicyError("invalid comparison")
            cls = {
                "eq": exp.EQ,
                "ne": exp.NEQ,
                "gt": exp.GT,
                "gte": exp.GTE,
                "lt": exp.LT,
                "lte": exp.LTE,
            }[op]
            return cast(
                exp.Expression,
                cls(this=ref, expression=_literal(value, family, column.engine_type)),
            )
        if op in {"in", "not_in"}:
            if family not in {"text", "int", "number", "date"}:
                raise PolicyError("invalid membership type")
            if not isinstance(value, (tuple, list)):
                if not isinstance(node["value"], dict) or set(node["value"]) != {"var"}:
                    raise PolicyError("membership needs list")
                value = [value]
            if not 1 <= len(value) <= 1000:
                raise PolicyError("invalid membership length")
            result = exp.In(
                this=ref, expressions=[_literal(v, family, column.engine_type) for v in value]
            )
            return exp.Not(this=result) if op == "not_in" else result
        if op == "between":
            if family not in {"int", "number", "date", "timestamp"}:
                raise PolicyError("invalid between type")
            if not isinstance(value, (tuple, list)) or len(value) != 2:
                raise PolicyError("between needs two values")
            return exp.Between(
                this=ref,
                low=_literal(value[0], family, column.engine_type),
                high=_literal(value[1], family, column.engine_type),
            )
        if op in {"contains", "starts_with"}:
            if family != "text":
                raise PolicyError("invalid text operator")
            return exp.Anonymous(this=op, expressions=[ref, _literal(value, family, "VARCHAR")])
        if op == "in_range":
            if family not in {"date", "timestamp"}:
                raise PolicyError("invalid range type")
            lo, hi = self._dates(value)
            if family == "date":
                return exp.Between(
                    this=ref,
                    low=_literal(lo.isoformat(), family, "DATE"),
                    high=_literal(hi.isoformat(), family, "DATE"),
                )
            tz = ZoneInfo(self.p.timezone)
            start = datetime.combine(lo, datetime.min.time(), tz)
            end = datetime.combine(hi + timedelta(days=1), datetime.min.time(), tz)
            return cast(
                exp.Expression,
                exp.and_(
                    exp.GTE(
                        this=ref.copy(),
                        expression=_literal(start.isoformat(), family, column.engine_type),
                    ),
                    exp.LT(
                        this=ref.copy(),
                        expression=_literal(end.isoformat(), family, column.engine_type),
                    ),
                ),
            )
        raise PolicyError("unknown filter operator")

    def _column(self, key: object) -> ColumnSpec:
        if not isinstance(key, str):
            raise PolicyError("invalid column reference")
        found = [c for c in self.ds.columns if key == str(c.id)]
        if len(found) != 1 or (found[0].is_system and not found[0].removed):
            raise PolicyError("invalid stored column reference")
        return found[0]

    def _resolve(self, value: object) -> object:
        if not isinstance(value, dict) or set(value) != {"var"}:
            return value
        if self.p.kind != "member":
            raise PolicyError("app variable not applicable")
        var = value["var"]
        if not isinstance(var, str):
            raise PolicyError("invalid variable")
        values: dict[str, object] = {
            "$user.id": str(self.p.user_id),
            "$user.department": str(self.p.department_id) if self.p.department_id else None,
            "$user.department_tree": tuple(str(x) for x in sorted(self.p.department_tree)),
            "$user.roles": tuple(sorted(self.p.roles | {self.p.account_role})),
        }
        if var.startswith("$user.attr."):
            result = self.p.attrs.get(var.removeprefix("$user.attr."))
        elif var in values:
            result = values[var]
        else:
            raise PolicyError("unknown variable")
        if result is None or result == () or result == []:
            raise MissingValue
        return result

    def _dates(self, value: object) -> tuple[date, date]:
        if not isinstance(value, dict):
            raise PolicyError("invalid range")
        today = self.now.astimezone(ZoneInfo(self.p.timezone)).date()
        try:
            if set(value) == {"from", "to"}:
                lo, hi = date.fromisoformat(value["from"]), date.fromisoformat(value["to"])
            elif set(value) == {"rel"} and value["rel"] == "today":
                lo = hi = today
            elif set(value) == {"rel"} and value["rel"] == "yesterday":
                lo = hi = today - timedelta(days=1)
            elif (
                set(value) == {"rel"}
                and isinstance(value["rel"], str)
                and value["rel"].startswith("last_n_days:")
            ):
                n = int(value["rel"].split(":")[1])
                if not 1 <= n <= 36600:
                    raise ValueError
                lo, hi = today - timedelta(days=n - 1), today
            elif set(value) == {"rel"} and value["rel"] in {"this_month", "last_month"}:
                first = today.replace(day=1)
                if value["rel"] == "this_month":
                    lo, hi = first, first.replace(day=monthrange(first.year, first.month)[1])
                else:
                    hi = first - timedelta(days=1)
                    lo = hi.replace(day=1)
            elif (
                set(value) == {"rel"}
                and isinstance(value["rel"], str)
                and value["rel"].startswith("last_n_months:")
            ):
                n = int(value["rel"].split(":")[1])
                if not 1 <= n <= 1200:
                    raise ValueError
                year, month = divmod(today.year * 12 + today.month - 1 - n, 12)
                month += 1
                lo = date(year, month, min(today.day, monthrange(year, month)[1]))
                lo += timedelta(days=1)
                hi = today
            else:
                raise ValueError
            if lo > hi:
                raise ValueError
        except (TypeError, ValueError, OverflowError) as exc:
            raise PolicyError("invalid date range") from exc
        return lo, hi

    def _inherit(self, spec: object) -> exp.Expression:
        self.inherits += 1
        if self.p.kind != "member" or self.inherits > 2 or not isinstance(spec, dict):
            raise PolicyError("invalid inherit")
        if set(spec) != {"object", "match", "columns"}:
            raise PolicyError("invalid inherit shape")
        key, match, keys = spec["object"], spec["match"], spec["columns"]
        if (
            not isinstance(key, str)
            or not isinstance(match, str)
            or match not in {"record_id", "identity"}
            or not isinstance(keys, list)
            or not (len(keys) == 1 if match == "record_id" else 1 <= len(keys) <= 3)
        ):
            raise PolicyError("invalid inherit shape")
        columns = [self._column(k) for k in keys]
        if any(_family(c.engine_type) != "text" or c.removed for c in columns):
            raise PolicyError("invalid inherit columns")
        data = self.visible.get((key, match))
        if data is None:
            raise PolicyError("zens_unavailable")
        if self.ds.object_key == key:
            self.hidden.update(data.hidden_properties)
        if data.unrestricted:
            return exp.true()
        if not data.keys:
            return exp.false()
        if len(data.keys) > 20000:
            raise PolicyError("inherit_set_too_large")
        if any(
            len(row) != len(columns) or not all(isinstance(k, str) for k in row)
            for row in data.keys
        ):
            raise PolicyError("invalid visible keys")
        name = f"__vis_{len(self.relations)}"
        self.relations.append(VisibleRelation(name, data.keys))
        refs = []
        for c in columns:
            ref: exp.Expression = exp.Cast(
                this=exp.column(c.physical, table="__src", quoted=True),
                to=exp.DataType.build("VARCHAR"),
            )
            if match == "identity":
                ref = exp.Trim(this=ref)
            refs.append(ref)
        comparisons = [
            exp.EQ(this=exp.column(f"k{i + 1}", table="__v", quoted=True), expression=ref)
            for i, ref in enumerate(refs)
        ]
        query = exp.select(exp.Literal.number(1)).from_(
            exp.Table(
                this=exp.to_identifier(name, quoted=True),
                alias=exp.TableAlias(this=exp.to_identifier("__v", quoted=True)),
            )
        )
        present = exp.Exists(this=query.where(exp.and_(*comparisons)))
        nulls = [exp.Is(this=ref.copy(), expression=exp.Null()) for ref in refs]
        return exp.Case(ifs=[exp.If(this=exp.or_(*nulls), true=exp.Null())], default=present)


def _family(engine_type: str) -> str:
    t = engine_type.upper()
    if t in {"VARCHAR", "UUID"}:
        return "text"
    if t in {
        "TINYINT",
        "SMALLINT",
        "INTEGER",
        "BIGINT",
        "HUGEINT",
        "UTINYINT",
        "USMALLINT",
        "UINTEGER",
        "UBIGINT",
        "UHUGEINT",
    }:
        return "int"
    if t in {"FLOAT", "DOUBLE"} or t.startswith("DECIMAL("):
        return "number"
    if t == "BOOLEAN":
        return "bool"
    if t == "DATE":
        return "date"
    if t in {"TIMESTAMP", "TIMESTAMP_S", "TIMESTAMP_MS", "TIMESTAMP_NS", "TIMESTAMPTZ"}:
        return "timestamp"
    raise PolicyError("unsupported filter type")


def _literal(value: object, family: str, engine_type: str) -> exp.Expression:
    if family == "text" and isinstance(value, str) and len(value) <= 1000:
        return exp.Literal.string(value)
    if family == "bool" and isinstance(value, bool):
        return exp.Boolean(this=value)
    if family in {"int", "number"} and not isinstance(value, bool):
        if isinstance(value, (str, int, float, Decimal)):
            try:
                number = Decimal(str(value))
                if (
                    not number.is_finite()
                    or (
                        family == "int"
                        and (isinstance(value, str) or number != number.to_integral_value())
                    )
                    or len(str(value)) > 1000
                    or abs(number.adjusted()) > 1000
                ):
                    raise InvalidOperation
                return exp.Literal.number(str(number))
            except InvalidOperation as exc:
                raise PolicyError("invalid numeric literal") from exc
    if family in {"date", "timestamp"} and isinstance(value, str) and len(value) <= 100:
        try:
            if family == "date":
                parsed = date.fromisoformat(value)
                if parsed.isoformat() != value:
                    raise ValueError
            else:
                ts = datetime.fromisoformat(value)
                if ts.tzinfo is None or "T" not in value:
                    raise ValueError
            return exp.Cast(this=exp.Literal.string(value), to=exp.DataType.build(engine_type))
        except ValueError as exc:
            raise PolicyError("invalid date literal") from exc
    raise PolicyError("filter literal type mismatch")
