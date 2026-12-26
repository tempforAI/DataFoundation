"""Production SQL gateway parser and AST rewrite (07 §§15–23). No execution.
Exact V1 allowlist migrated from the checked-in research proof of concept.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Any
from uuid import UUID

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, ParseError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, traverse_scope

from datafoundation.policy.decision import (
    ColumnRule,
    ColumnSpec,
    DatasetSpec,
    Decision,
    Grant,
    PolicyError,
    PolicyPrincipal,
    VisibleRelation,
    VisibleSet,
    decide,
)
from datafoundation.policy.masking import mask_expression
from datafoundation.policy.native_system import SYSTEM_TYPES, NativeSystemMountWitness

from .lineage import describe_lineage
from .syntax import (
    ALLOWED_ROOTS,
    DIALECT,
    MAX_SQL_CHARS,
    _check_allowed,
    _check_series,
)
from .syntax import GatewayError as GatewayError
from .syntax import _parse_single as _parse_single

_SRC_ALIAS = "__src"
_CTE_PREFIX = "__cte_"


@dataclass(frozen=True)
class CatalogEntry:
    """Server-registered physical relation; not accepted directly from user input."""

    dataset: DatasetSpec
    physical: tuple[str, str, str] = field(repr=False)
    required_filters: tuple[str, ...] = ()
    api_requires_parameters: bool = False
    row_estimate: int | None = None
    # Future trusted native mounted catalog observation only. Existing
    # production _current_catalog does not propagate or synthesize it.
    native_system_mount: NativeSystemMountWitness | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Rewritten:
    sql: str = field(repr=False)
    max_rows: int
    datasets: tuple[str, ...]
    parameters: Mapping[str, object] = field(repr=False)
    visible_relations: tuple[VisibleRelation, ...]
    output_masks: tuple[bool, ...] = ()
    referenced_columns: tuple[tuple[str, str, str], ...] = ()


@dataclass(frozen=True)
class _Dataset:
    entry: CatalogEntry
    decision: Decision
    exposed: tuple[ColumnSpec, ...]

    @property
    def key(self) -> str:
        return f"{self.entry.dataset.space}.{self.entry.dataset.name}"


def rewrite(
    sql: str,
    catalog: Mapping[str, CatalogEntry],
    principal: PolicyPrincipal,
    grants: tuple[Grant, ...],
    now: datetime,
    *,
    purpose: str = "query",
    max_rows: int | None = None,
    visible_sets: Mapping[tuple[str, str], VisibleSet] | None = None,
    trusted_result_refs: tuple[str, ...] = (),
) -> Rewritten:
    """Recompute current authorization from the trusted policy snapshot.

    The future executor must register only returned visible relations, bind the
    returned parameters, and use the tenant's locked engine. Never run input SQL.
    """
    if (
        purpose not in ("query", "export")
        or now.tzinfo is None
        or not isinstance(principal.tenant_id, UUID)
    ):
        raise GatewayError("policy_error", "invalid gateway bounds")
    if principal.channel not in ("web", "sql", "dashboard", "agent", "open_api"):
        raise GatewayError("policy_error", "invalid gateway channel")
    if not (
        (principal.kind == "member" and isinstance(principal.user_id, UUID))
        or (
            principal.kind == "app"
            and isinstance(principal.app_id, UUID)
            and principal.channel == "open_api"
        )
    ):
        raise GatewayError("policy_error", "invalid gateway principal")
    platform = 200 if principal.channel == "agent" else 10_000
    if purpose == "export":
        if principal.channel not in ("web", "sql"):
            raise GatewayError("policy_error", "invalid export channel")
        platform = 1_000_000
    if max_rows is None:
        max_rows = platform
    if type(max_rows) is not int or not 1 <= max_rows <= platform:
        raise GatewayError("policy_error", "invalid gateway bounds")
    if trusted_result_refs and (
        principal.channel != "agent"
        or purpose != "query"
        or len(trusted_result_refs) != len(set(trusted_result_refs))
        or any(not re.fullmatch(r"r(?:[1-9]|1[0-9]|20)", code) for code in trusted_result_refs)
    ):
        raise GatewayError("internal_error", "invalid trusted result expansion")
    if (
        principal.channel == "agent"
        and isinstance(sql, str)
        and len(sql) > 20_000
        and not trusted_result_refs
    ):
        raise GatewayError("input_too_large", "SQL too long")
    params: dict[str, object] = {}
    visible: list[VisibleRelation] = []
    try:
        root = _parse_single(
            sql, result_ctes=frozenset(f"__df_result_{code}" for code in trusted_result_refs)
        )
        _check_allowed(root)
        refs = _resolve_tables(root)
        explicit_system = _explicit_system_columns(root, refs, principal, purpose)
        datasets = _authorize(
            refs,
            catalog,
            principal,
            grants,
            now,
            purpose,
            visible_sets,
            explicit_system=explicit_system,
        )
        sources = {ds.entry.physical[0].lower() for ds in datasets.values()}
        if len(sources) > 4:
            raise GatewayError("too_complex", "too many sources")
        if len(sources) > 1 and any(
            ds.entry.physical[0].startswith("src_")
            and (ds.entry.row_estimate is None or ds.entry.row_estimate > 1_000_000)
            for ds in datasets.values()
        ):
            raise GatewayError("cross_source_too_large", "cross-source relation exceeds bound")
        root = _qualify_columns(root, datasets)
        _required_filters(root, datasets)
        lineage = describe_lineage(
            root,
            {
                key: {c.name: ds.decision.cols[c.id] for c in ds.exposed}
                for key, ds in datasets.items()
            },
        )
        expected = _rewrite_tables(root, datasets, params, visible)
        _apply_limit(root, max_rows)
        out = root.sql(dialect=DIALECT, identify=True, comments=False)
        _verify_output(out, datasets, params, visible, expected=expected)
    except RecursionError:
        raise GatewayError("too_complex", "query nesting too deep") from None
    except PolicyError:
        raise GatewayError("policy_error", "authorization unavailable") from None
    return Rewritten(
        out,
        max_rows,
        tuple(datasets),
        MappingProxyType(dict(params)),
        tuple(visible),
        lineage.output_masks,
        lineage.referenced,
    )


# ---------------------------------------------------------------------------
# 3. 名称解析与授权
# ---------------------------------------------------------------------------


def _resolve_tables(root: exp.Expression) -> list[tuple[exp.Table, exp.CTE | None]]:
    """返回每个表引用及其指向的 CTE(基表为 None)。CTE 可见范围按 sqlglot 作用域判断。"""
    refs: list[tuple[exp.Table, exp.CTE | None]] = []
    try:
        scopes = list(traverse_scope(root))
    except OptimizeError:
        raise GatewayError("syntax_not_allowed", "无法确定作用域") from None
    for scope in scopes:
        for table in scope.tables:
            source = (
                scope.sources.get(table.alias_or_name)
                if not table.db and not table.catalog
                else None
            )
            cte = source.expression.parent if isinstance(source, Scope) else None
            if cte is not None and not isinstance(cte, exp.CTE):
                raise GatewayError("internal_error", "表引用作用域无效")
            refs.append((table, cte))
    # 防御:作用域遍历必须覆盖树上每一个表引用,漏一个就拒绝,不让它原样流到 DuckDB。
    covered = {id(t) for t, _ in refs}
    if len(covered) != len(refs):
        raise GatewayError("syntax_not_allowed", "ambiguous table scope")
    for table in root.find_all(exp.Table):
        if id(table) not in covered:
            raise GatewayError("syntax_not_allowed", "无法确定表引用作用域")
    return refs


def referenced_datasets(
    sql: str,
    catalog: Mapping[str, CatalogEntry],
    tenant: UUID,
    trusted_result_refs: tuple[str, ...] = (),
) -> tuple[DatasetSpec, ...]:
    """Resolve only registered logical datasets before requesting visibility."""
    root = _parse_single(
        sql, result_ctes=frozenset(f"__df_result_{code}" for code in trusted_result_refs)
    )
    _check_allowed(root)
    found: dict[str, DatasetSpec] = {}
    for table, cte in _resolve_tables(root):
        if cte is not None or isinstance(table.this, exp.GenerateSeries):
            continue
        if table.catalog or not table.db:
            raise GatewayError("dataset_not_found", "dataset unavailable")
        key = f"{table.db.lower()}.{table.name.lower()}"
        entry = catalog.get(key)
        if (
            entry is None
            or entry.dataset.tenant_id != tenant
            or entry.dataset.space == "result"
            or key != f"{entry.dataset.space}.{entry.dataset.name}"
        ):
            raise GatewayError("dataset_not_found", "dataset unavailable")
        if entry.dataset.kind == "api":
            raise GatewayError("api_dataset_not_queryable", "use api_fetch")
        found[key] = entry.dataset
    return tuple(found.values())


_LOGICAL = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


def _explicit_system_columns(
    root: exp.Expression,
    refs: list[tuple[exp.Table, exp.CTE | None]],
    principal: PolicyPrincipal,
    purpose: str,
) -> frozenset[str]:
    wanted = frozenset(
        c.name.lower() for c in root.find_all(exp.Column) if c.name.lower() in SYSTEM_TYPES
    )
    if not wanted:
        return wanted
    # First atom only one direct base scope. Never allow one explicit field
    # to widen an unrelated star, CTE, join or subquery. COUNT(*) is a row
    # aggregate; ordinary projection-star semantics remain unchanged.
    if (
        principal.kind != "member"
        or principal.account_role != "owner"
        or principal.channel not in {"sql", "web"}
        or purpose != "query"
        or not isinstance(root, exp.Select)
        or len(refs) != 1
        or refs[0][1] is not None
        or root.args.get("with_") is not None
        or root.args.get("joins")
        or sum(1 for _ in root.find_all(exp.Select)) != 1
        or any(not isinstance(star.parent, exp.Count) for star in root.find_all(exp.Star))
    ):
        raise GatewayError("column_not_found", "列不存在")
    return wanted


def _registered_column(entry: CatalogEntry, col: ColumnSpec) -> bool:
    if col.removed and col.is_system and col.name == f"_df_retired_{col.id.hex}":
        # The retained identifier still participates in stale grant checks,
        # but never enters projection or physical column mapping.
        return True
    if col.is_system and not col.removed:
        return (
            col.name in SYSTEM_TYPES
            and col.physical == col.name
            and col.engine_type == SYSTEM_TYPES[col.name]
            and col.sensitivity == "secret"
            and col.mask_fn is None
            and col.semantic_type is None
            and col.object_property is None
            and entry.dataset.native_system_identity is not None
        )
    return (
        _LOGICAL.fullmatch(col.name) is not None
        and bool(col.physical)
        and not any(ord(x) < 32 for x in col.physical)
    )


def _authorize(
    refs: list[tuple[exp.Table, exp.CTE | None]],
    catalog: Mapping[str, CatalogEntry],
    principal: PolicyPrincipal,
    grants: tuple[Grant, ...],
    now: datetime,
    purpose: str,
    visible_sets: Mapping[tuple[str, str], VisibleSet] | None,
    *,
    explicit_system: frozenset[str] = frozenset(),
) -> dict[str, _Dataset]:
    datasets: dict[str, _Dataset] = {}
    ordered = sorted(refs, key=lambda item: item[0].this.meta.get("start", MAX_SQL_CHARS))
    for table, cte in ordered:
        if cte is not None or isinstance(table.this, exp.GenerateSeries):
            continue
        if table.catalog or not table.db:
            raise GatewayError("dataset_not_found", "数据集不存在")
        key = f"{table.db.lower()}.{table.name.lower()}"
        if key in datasets:
            continue
        entry = catalog.get(key)
        if (
            entry is None
            or entry.dataset.tenant_id != principal.tenant_id
            or entry.dataset.space == "result"
        ):
            raise GatewayError("dataset_not_found", "数据集不存在")
        ds = entry.dataset
        if key != f"{ds.space}.{ds.name}" or not all(
            _LOGICAL.fullmatch(x) for x in (ds.space, ds.name)
        ):
            raise GatewayError("policy_error", "catalog mapping invalid")
        physical = entry.physical
        if len(physical) != 3 or any(
            not isinstance(x, str) or not x or len(x) > 256 or any(ord(c) < 32 for c in x)
            for x in physical
        ):
            raise GatewayError("policy_error", "catalog mapping invalid")
        if not (
            physical[0] == "lake"
            or physical[0].startswith("src_")
            or physical[0] == "memory"
            or (
                physical[0] == "temp"
                and physical[1] == "main"
                and physical[2] == f"snap_{ds.id.hex}"
            )
        ):
            raise GatewayError("policy_error", "catalog mapping invalid")
        if any(x.lower().startswith(("__", "pg_catalog", "information_schema")) for x in physical):
            raise GatewayError("policy_error", "catalog mapping invalid")
        if len({c.name.lower() for c in ds.columns}) != len(ds.columns) or any(
            not _registered_column(entry, c) for c in ds.columns
        ):
            raise GatewayError("policy_error", "invalid registered columns")
        active_system = any(c.is_system and not c.removed for c in ds.columns)
        if ds.native_system_identity is not None and physical[0] == "lake" and not active_system:
            raise GatewayError("policy_error", "native system shape unavailable")
        if active_system:
            witness = entry.native_system_mount
            if (
                type(witness) is not NativeSystemMountWitness
                or witness.observed != ds.native_system_identity
                or physical != ("lake", "raw", ds.name)
            ):
                raise GatewayError("policy_error", "native catalog unavailable")
        d = decide(
            principal,
            ds,
            purpose,
            grants,
            now,
            visible_sets=visible_sets,
            explicit_system=explicit_system,
        )
        if not d.allowed:
            if not d.discoverable or d.reason == "all_columns_hidden":
                raise GatewayError("dataset_not_found", "数据集不存在")
            discover = decide(principal, ds, "discover", grants, now, visible_sets=visible_sets)
            if not discover.allowed or not any(
                rule != ColumnRule.HIDDEN for rule in discover.cols.values()
            ):
                raise GatewayError("dataset_not_found", "数据集不存在")
            if (
                purpose == "export"
                and decide(principal, ds, "query", grants, now, visible_sets=visible_sets).allowed
            ):
                raise GatewayError("dataset_export_forbidden", "数据集禁止导出")
            raise GatewayError("dataset_query_forbidden", "数据集禁止查询")
        if entry.api_requires_parameters or ds.kind == "api":
            raise GatewayError("api_dataset_not_queryable", "暂不支持接口数据集直接查询")
        exposed = tuple(
            c
            for c in ds.columns
            if d.cols.get(c.id, ColumnRule.HIDDEN) != ColumnRule.HIDDEN
            and not c.removed
            and (not c.is_system or c.name in explicit_system)
        )
        if not exposed:
            raise GatewayError("dataset_not_found", "数据集不存在")
        datasets[key] = _Dataset(entry, d, exposed)
    return datasets


# ---------------------------------------------------------------------------
# 4. 列校验(借 sqlglot qualify,补一道它漏掉的检查)
# ---------------------------------------------------------------------------

_COLUMN_ERRORS = (
    re.compile(r"Column '(.+?)' could not be resolved"),
    re.compile(r"Unknown column: (\S+)"),
    re.compile(r"Cannot automatically join: (\S+)"),
)


def _qualify_columns(root: exp.Expression, datasets: dict[str, _Dataset]) -> exp.Expression:
    schema: dict[str, Any] = {}
    for ds in datasets.values():
        space, name = ds.key.split(".", 1)
        schema.setdefault(space, {})[name] = {
            c.name: ("VARCHAR" if ds.decision.cols[c.id] == ColumnRule.MASK else c.engine_type)
            for c in ds.exposed
        }
    try:
        root = qualify(
            root, dialect=DIALECT, schema=schema, validate_qualify_columns=True, identify=True
        )
    except OptimizeError as e:
        text = str(e)
        for pattern in _COLUMN_ERRORS:
            m = pattern.search(text)
            if m:
                raise GatewayError("column_not_found", "列不存在") from None
        raise GatewayError("syntax_not_allowed", "查询结构不支持") from None
    # qualify may introduce new node classes.
    #   qualify 把 o 改写成 TableColumn。所以白名单要在 qualify 之后的树上再查一遍。
    _check_allowed(root)
    # qualify may leave unknown HAVING columns unqualified.
    # qualify 之后,合法的未限定列只剩「引用本层 SELECT 别名」一种,其余一律按列不存在处理。
    for col in root.find_all(exp.Column):
        if col.table or isinstance(col.this, exp.Star):
            continue
        query = col.find_ancestor(exp.Select, exp.SetOperation)
        names = {n.lower() for n in query.named_selects} if query is not None else set()
        if col.name.lower() not in names:
            raise GatewayError("column_not_found", "列不存在")
    return root


# ---------------------------------------------------------------------------
# 5. 改写:基表 → 安全派生表;CTE 改名
# ---------------------------------------------------------------------------


def _required_filters(root: exp.Expression, datasets: Mapping[str, _Dataset]) -> None:
    for table, cte in _resolve_tables(root):
        if cte is not None or isinstance(table.this, exp.GenerateSeries):
            continue
        ds = datasets.get(f"{table.db.lower()}.{table.name.lower()}")
        if ds is None:
            raise GatewayError("internal_error", "unresolved relation")
        required = set(ds.entry.required_filters)
        if not required:
            continue
        parent = table.find_ancestor(exp.Select)
        alias = table.alias_or_name.lower()
        terms: list[exp.Expression] = []
        if parent is not None and isinstance(parent.args.get("where"), exp.Where):
            terms.append(parent.args["where"].this)
        if (
            isinstance(table.parent, exp.Join)
            and not table.parent.side
            and table.parent.kind in ("", "INNER")
            and table.parent.args.get("on")
        ):
            terms.append(table.parent.args["on"])
        if isinstance(table.parent, exp.From) and parent is not None:
            joins = parent.args.get("joins") or []
            if all(
                isinstance(join, exp.Join) and not join.side and join.kind in ("", "INNER")
                for join in joins
            ):
                terms.extend(
                    join.args["on"]
                    for join in joins
                    if isinstance(join.args.get("on"), exp.Expression)
                )
        valid = False
        while terms:
            term = terms.pop()
            if isinstance(term, exp.Paren):
                terms.append(term.this)
                continue
            if isinstance(term, exp.And):
                terms.extend((term.this, term.expression))
                continue
            if not isinstance(
                term, (exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.In, exp.Between)
            ):
                continue
            col = term.this
            if (
                not isinstance(col, exp.Column)
                or col.table.lower() != alias
                or col.name.lower() not in required
            ):
                continue
            if isinstance(term, exp.In):
                valid = (
                    not term.args.get("query")
                    and bool(term.expressions)
                    and all(isinstance(x, exp.Literal) for x in term.expressions)
                )
            elif isinstance(term, exp.Between):
                valid = all(isinstance(term.args.get(k), exp.Literal) for k in ("low", "high"))
            else:
                valid = isinstance(term.expression, exp.Literal)
            if valid:
                break
        if not valid:
            raise GatewayError("required_filter_missing", "数据集需要过滤条件")


def _literal_bind(node: exp.Expression, params: dict[str, object]) -> exp.Expression:
    if not isinstance(node, exp.Literal):
        return node
    name = f"df_p_{len(params)}"
    if node.is_string:
        value: object = node.this
    else:
        try:
            number = Decimal(str(node.this))
            if not number.is_finite():
                raise InvalidOperation
            value = int(number) if number == number.to_integral_value() else number
        except (ValueError, InvalidOperation):
            raise GatewayError("policy_error", "invalid policy value") from None
    params[name] = value
    return exp.Placeholder(this=name)


def _rewrite_tables(
    root: exp.Expression,
    datasets: Mapping[str, _Dataset],
    params: dict[str, object],
    visible: list[VisibleRelation],
) -> Counter[tuple[str, ...]]:
    expected: Counter[tuple[str, ...]] = Counter()
    refs = _resolve_tables(root)
    cte_names = {id(cte): f"{_CTE_PREFIX}{i}" for i, cte in enumerate(root.find_all(exp.CTE))}
    for table, cte in refs:
        if isinstance(table.this, exp.GenerateSeries):
            continue
        if cte is not None:
            table.set("this", exp.to_identifier(cte_names[id(cte)]))
            continue
        ds = datasets.get(f"{table.db.lower()}.{table.name.lower()}")
        if ds is None:
            raise GatewayError("internal_error", "unresolved relation")
        expected[tuple(name.lower() for name in ds.entry.physical)] += 1
        alias = table.args.get("alias") or exp.TableAlias(this=exp.to_identifier(table.name))
        table.replace(exp.Subquery(this=_safe_select(ds, params, visible), alias=alias.copy()))
    for cte in root.find_all(exp.CTE):
        cte.args["alias"].set("this", exp.to_identifier(cte_names[id(cte)]))
    return expected


def _safe_select(
    ds: _Dataset, params: dict[str, object], visible: list[VisibleRelation]
) -> exp.Select:
    projections = []
    for col in ds.exposed:
        ref = exp.column(col.physical, table=_SRC_ALIAS, quoted=True)
        value = ref if ds.decision.cols[col.id] == ColumnRule.VISIBLE else mask_expression(col)
        projections.append(exp.alias_(value, col.name, quoted=True))
    a, b, c = ds.entry.physical
    table = exp.Table(
        this=exp.to_identifier(c, quoted=True),
        db=exp.to_identifier(b, quoted=True),
        catalog=exp.to_identifier(a, quoted=True),
        alias=exp.TableAlias(this=exp.to_identifier(_SRC_ALIAS, quoted=True)),
    )
    select = exp.select(*projections).from_(table)
    rows = ds.decision.rows.copy()
    rename = {}
    used = {t.name for t in rows.find_all(exp.Table)}
    for relation in ds.decision.relations:
        if relation.name not in used:
            continue
        name = f"__vis_{len(visible)}"
        rename[relation.name] = name
        visible.append(VisibleRelation(name, relation.keys))
    for t in rows.find_all(exp.Table):
        if t.name not in rename or t.db or t.catalog:
            raise GatewayError("policy_error", "invalid policy relation")
        t.set("this", exp.to_identifier(rename[t.name], quoted=True))
    # Bind policy values, including strings containing arbitrary punctuation. A
    # named placeholder remains correct even when generator reorders expressions.
    rows = rows.transform(lambda node: _literal_bind(node, params))
    return select.where(rows)


def _apply_limit(root: exp.Expression, max_rows: int) -> None:
    cap = max_rows + 1
    limit = root.args.get("limit")
    if limit is None:
        root.set("limit", exp.Limit(expression=exp.Literal.number(cap)))
    elif int(limit.expression.this) > cap:
        limit.set("expression", exp.Literal.number(cap))


def _verify_output(
    sql: str,
    datasets: Mapping[str, _Dataset],
    params: Mapping[str, object],
    visible: list[VisibleRelation],
    *,
    expected: Counter[tuple[str, ...]] | None = None,
) -> None:
    try:
        parsed = [
            x for x in sqlglot.parse(sql, read=DIALECT, error_message_context=0) if x is not None
        ]
        if len(parsed) != 1:
            raise GatewayError("internal_error", "gateway output invalid")
        root = parsed[0]
    except ParseError:
        raise GatewayError("internal_error", "gateway output invalid") from None
    if type(root) not in ALLOWED_ROOTS:
        raise GatewayError("internal_error", "gateway output invalid")
    physical = {tuple(p.lower() for p in ds.entry.physical) for ds in datasets.values()}
    ctes = {cte.alias.lower() for cte in root.find_all(exp.CTE)}
    visible_names = {relation.name for relation in visible}
    actual: Counter[tuple[str, ...]] = Counter()
    for table in root.find_all(exp.Table):
        if isinstance(table.this, exp.GenerateSeries):
            try:
                _check_series(table.this)
            except GatewayError:
                raise GatewayError("internal_error", "gateway output invalid series") from None
            continue
        name = tuple(p.name.lower() for p in table.parts)
        if isinstance(table.this, exp.Identifier) and len(name) == 1:
            if name[0] in ctes and name[0].startswith(_CTE_PREFIX):
                continue
            if name[0] in visible_names and table.alias == "__v":
                continue
        if (
            isinstance(table.this, exp.Identifier)
            and name in physical
            and table.alias == _SRC_ALIAS
        ):
            parent = table.parent
            safe = parent.parent if isinstance(parent, exp.From) else None
            if (
                not isinstance(safe, exp.Select)
                or not isinstance(safe.parent, exp.Subquery)
                or not isinstance(safe.args.get("where"), exp.Where)
            ):
                raise GatewayError(
                    "internal_error", "physical relation outside security projection"
                )
            actual[name] += 1
            continue
        raise GatewayError("internal_error", "gateway output contains unknown relation")
    if expected is not None and actual != expected:
        raise GatewayError("internal_error", "gateway output substitution mismatch")
    bound = {p.name for p in root.find_all(exp.Placeholder)}
    if bound != set(params):
        raise GatewayError("internal_error", "gateway output parameter mismatch")
