"""Restrictive action SQL grammar and PostgreSQL bind-only rendering (06 §7.3)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError

from .params import ActionFailure

_DIALECT = {"postgresql": "postgres", "mysql": "mysql", "sqlserver": "tsql"}
_SYSTEM = {
    "information_schema",
    "pg_catalog",
    "mysql",
    "sys",
    "performance_schema",
    "master",
    "msdb",
}
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}\Z")
_COMPARE = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)
_VALUE_FUNCS = (exp.CurrentTimestamp, exp.Coalesce, exp.Upper, exp.Lower, exp.Trim)


@dataclass(frozen=True)
class TableShape:
    schema: str
    name: str
    columns: frozenset[str]
    primary_key: tuple[str, ...]
    base_table: bool = True
    engine: str = ""


@dataclass(frozen=True)
class Plan:
    statement: exp.Expression
    kind: str
    shape: TableShape
    changed: tuple[str, ...]
    where: exp.Expression | None


def _fail() -> None:
    raise ActionFailure("action_sql_forbidden")


def _name(identifier: exp.Expression | None) -> str:
    if not isinstance(identifier, exp.Identifier) or not _IDENT.fullmatch(identifier.name):
        raise ActionFailure("action_sql_forbidden")
    return identifier.name if identifier.args.get("quoted") else identifier.name.lower()


def _column(node: exp.Expression, shape: TableShape) -> str:
    if not isinstance(node, exp.Column) or node.table or node.db or node.catalog:
        raise ActionFailure("action_sql_forbidden")
    name = _name(node.this)
    if name not in shape.columns:
        raise ActionFailure("action_sql_forbidden")
    return name


def _placeholder(node: exp.Expression, schema: dict[str, Any], *, array: bool = False) -> bool:
    if not isinstance(node, exp.Placeholder):
        return False
    name = node.name
    if not name or name not in schema or (schema[name].get("type") == "array") != array:
        _fail()
    return True


def _value(
    node: exp.Expression,
    schema: dict[str, Any],
    shape: TableShape,
    *,
    allow_column: bool = True,
    allow_functions: bool = True,
) -> None:
    if _placeholder(node, schema):
        return
    if isinstance(node, (exp.Literal, exp.Null, exp.Boolean)):
        return
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and not node.this.is_string:
        return
    if isinstance(node, exp.Column) and allow_column:
        _column(node, shape)
        return
    if isinstance(node, _VALUE_FUNCS) and allow_functions:
        for child in node.iter_expressions():
            _value(child, schema, shape, allow_column=allow_column)
        return
    _fail()


def _where(node: exp.Expression, shape: TableShape, schema: dict[str, Any]) -> set[str]:
    if isinstance(node, exp.Paren):
        return _where(node.this, shape, schema)
    if isinstance(node, exp.And):
        return _where(node.this, shape, schema) | _where(node.expression, shape, schema)
    if isinstance(node, _COMPARE):
        column = _column(node.this, shape)
        _value(node.expression, schema, shape, allow_column=False, allow_functions=False)
        return (
            {column}
            if isinstance(node, exp.EQ) and isinstance(node.expression, exp.Placeholder)
            else set()
        )
    if isinstance(node, exp.In):
        column = _column(node.this, shape)
        if (
            node.args.get("query")
            or len(node.expressions) != 1
            or not _placeholder(node.expressions[0], schema, array=True)
        ):
            _fail()
        return {column}
    if isinstance(node, exp.Is):
        _column(node.this, shape)
        if not isinstance(node.expression, exp.Null):
            _fail()
        return set()
    if isinstance(node, exp.Not) and isinstance(node.this, exp.Is):
        _where(node.this, shape, schema)
        return set()
    _fail()
    return set()


def _allowed_args(node: exp.Expression, allowed: set[str]) -> None:
    if any(v not in (None, False, [], {}) and k not in allowed for k, v in node.args.items()):
        _fail()


def parse_action(
    statement: str,
    dialect: str,
    target_table: str,
    shape: TableShape,
    params_schema: dict[str, Any],
    where_mode: str = "key",
) -> Plan:
    if (
        dialect not in _DIALECT
        or len(statement) > 10000
        or "\x00" in statement
        or where_mode not in ("key", "bounded")
    ):
        _fail()
    if (
        not shape.base_table
        or not shape.primary_key
        or shape.schema.lower() in _SYSTEM
        or not _IDENT.fullmatch(shape.schema)
        or not _IDENT.fullmatch(shape.name)
        or target_table != f"{shape.schema}.{shape.name}"
        or (dialect == "mysql" and shape.engine.lower() != "innodb")
    ):
        _fail()
    try:
        trees = sqlglot.parse(statement, read=_DIALECT[dialect])
    except (ParseError, TokenError, ValueError):
        raise ActionFailure("action_sql_forbidden") from None
    if len(trees) != 1 or not isinstance(trees[0], (exp.Update, exp.Insert, exp.Delete)):
        raise ActionFailure("action_sql_forbidden")
    tree = trees[0]
    if any(n.comments for n in tree.walk()):
        _fail()
    schema = params_schema.get("properties", {})
    table = tree.this
    changed = []
    if isinstance(tree, exp.Insert):
        _allowed_args(tree, {"this", "expression"})
        if (
            not isinstance(table, exp.Schema)
            or not isinstance(tree.expression, exp.Values)
            or len(tree.expression.expressions) != 1
        ):
            raise ActionFailure("action_sql_forbidden")
        cols = table.expressions
        table = table.this
        for col in cols:
            name = _name(col)
            if name not in shape.columns or name in changed:
                _fail()
            changed.append(name)
        row = tree.expression.expressions[0]
        if not isinstance(row, exp.Tuple) or len(row.expressions) != len(changed) or not changed:
            _fail()
        for value in row.expressions:
            _value(value, schema, shape, allow_column=False)
        where = None
        kind = "insert"
    else:
        _allowed_args(tree, {"this", "expressions", "where"})
        where_node = tree.args.get("where")
        if not isinstance(where_node, exp.Where):
            raise ActionFailure("action_sql_forbidden")
        where = where_node.this
        covered = _where(where, shape, schema)
        if where_mode == "key" and set(shape.primary_key) - covered:
            _fail()
        if isinstance(tree, exp.Update):
            for assignment in tree.expressions:
                if not isinstance(assignment, exp.EQ):
                    _fail()
                name = _column(assignment.this, shape)
                if name in changed or name in shape.primary_key:
                    _fail()
                changed.append(name)
                _value(assignment.expression, schema, shape)
            if not changed:
                _fail()
            kind = "update"
        else:
            kind = "delete"
    if not isinstance(table, exp.Table):
        raise ActionFailure("action_sql_forbidden")
    _allowed_args(table, {"this", "db"})
    if _name(table.this) != shape.name or _name(table.args.get("db")) != shape.schema:
        _fail()
    return Plan(tree, kind, shape, tuple(changed), where)


def bind_postgres(tree: exp.Expression, params: dict[str, Any]) -> tuple[str, tuple[Any, ...]]:
    values: list[Any] = []

    def parameter(value: Any) -> exp.Parameter:
        values.append(value)
        return exp.Parameter(this=exp.Literal.number(len(values)))

    def transform(node: exp.Expression) -> exp.Expression:
        if (
            isinstance(node, exp.In)
            and len(node.expressions) == 1
            and isinstance(node.expressions[0], exp.Placeholder)
        ):
            array = params.get(node.expressions[0].name)
            if not isinstance(array, list) or not array:
                raise ActionFailure("action_no_rows_matched")
            return exp.In(this=node.this.copy(), expressions=[parameter(v) for v in array])
        if isinstance(node, exp.Placeholder):
            if node.name not in params or isinstance(params[node.name], list):
                raise ActionFailure("action_params_invalid")
            return parameter(params[node.name])
        return node

    rendered = tree.copy().transform(transform, copy=False)
    if any(isinstance(n, exp.Placeholder) for n in rendered.walk()):
        raise ActionFailure("action_sql_forbidden")
    return rendered.sql(dialect="postgres"), tuple(values)


def preview_select(plan: Plan, params: dict[str, Any]) -> tuple[str, tuple[Any, ...]]:
    if plan.where is None:
        raise ActionFailure("action_sql_forbidden")
    columns = tuple(dict.fromkeys((*plan.shape.primary_key, *plan.changed)))
    query = (
        exp.select(*(exp.column(name, quoted=True) for name in columns))
        .from_(
            exp.Table(
                this=exp.to_identifier(plan.shape.name, quoted=True),
                db=exp.to_identifier(plan.shape.schema, quoted=True),
            )
        )
        .where(plan.where.copy())
        .limit(21)
        .lock(update=True)
    )
    return bind_postgres(query, params)
