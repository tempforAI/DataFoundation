"""SQL 网关最小实现(技术实测用,不是产品代码)。

职责:把用户写的一条 DuckDB 方言 SQL,按「目录 + 主体策略」改写成只能看到授权数据的 SQL。
上游:SQL 控制台、智能体工具、面板等一切取数入口;下游:DuckDB 执行。
对应方案:《02-总体架构》第 7 节「执行点唯一」与第 9 节「SQL 解析改写用 sqlglot」。

流水线:解析(单语句)→ 语法白名单 → 名称解析(CTE 遮蔽、别名、派生表)→ 授权
        → 列校验(qualify 后再过一遍白名单)→ 改写(基表换成安全派生表)→ 外层 LIMIT 上限+1
        → 生成 SQL → 输出自检。

关键决策(理由见 RESULT.md):
- 安全性靠「构造」而不是靠「检查」:每个基表引用都被替换成只含可见列、脱敏列已换成脱敏表达式、
  已注入行过滤的派生表,DuckDB 根本拿不到原表;列校验只负责给出友好的「列不存在」。
- 永远执行 sqlglot 重新生成的 SQL(去注释、标识符全加引号),不执行原文,消除两个解析器理解不一致的空间。
- 所有 CTE 改名为网关生成的名字:即使 sqlglot 与 DuckDB 对 CTE 可见范围判断不同,结果也只会是报错,
  不会让一个裸名落到真实物理表上。
- 白名单按节点类型精确匹配(不用 isinstance),子类不会混进来;集外语法一律拒绝。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import OptimizeError, ParseError, TokenError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, traverse_scope
from sqlglot.tokens import TokenType

DIALECT = "duckdb"
DEFAULT_MAX_ROWS = 200  # 《02》第 10 节:返回给模型的结果 ≤ 200 行

# 体量上限:挡住超长输入与深嵌套。数值是实测用初值,依据见 RESULT.md「深度与长度」。
# 深度上限主要用于控制改写耗时:sqlglot 处理 N 层左深链(AND 链、UNION 链)耗时随 N 超线性增长。
MAX_SQL_CHARS = 100_000
MAX_PAREN_DEPTH = 32
MAX_AST_DEPTH = 128

_SRC_ALIAS = "__src"  # 派生表内部给物理表起的别名
_CTE_PREFIX = "__cte_"  # 网关生成的 CTE 名前缀

# ---------------------------------------------------------------------------
# 语法白名单(可直接给网关规范引用;清单在 RESULT.md 有一份人读版)
# ---------------------------------------------------------------------------

ALLOWED_ROOTS = (exp.Select, exp.Union, exp.Intersect, exp.Except)

ALLOWED_STRUCTURE = frozenset({
    exp.Select, exp.Union, exp.Intersect, exp.Except, exp.Subquery,
    exp.From, exp.Join, exp.Where, exp.Group, exp.Having, exp.Qualify,
    exp.Order, exp.Ordered, exp.Limit, exp.Offset, exp.Distinct,
    exp.With, exp.CTE, exp.Table, exp.TableAlias, exp.Alias,
    exp.Identifier, exp.Column, exp.Star, exp.Literal, exp.Null, exp.Boolean,
    exp.Paren, exp.Window, exp.WindowSpec, exp.Filter,
    exp.DataType, exp.DataTypeParam, exp.Interval, exp.Var,
})

ALLOWED_OPERATORS = frozenset({
    exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.NullSafeEQ, exp.NullSafeNEQ,
    exp.And, exp.Or, exp.Not, exp.Is, exp.In, exp.Between, exp.Exists, exp.Like, exp.ILike,
    exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod, exp.Neg, exp.DPipe,
})

ALLOWED_FUNCTIONS = frozenset({
    # 聚合
    exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max, exp.CountIf, exp.Stddev, exp.StddevPop,
    exp.StddevSamp, exp.Variance, exp.VariancePop, exp.Median, exp.ApproxDistinct, exp.AnyValue,
    # 窗口
    exp.RowNumber, exp.Rank, exp.DenseRank, exp.Ntile, exp.PercentRank, exp.CumeDist,
    exp.Lag, exp.Lead, exp.FirstValue, exp.LastValue, exp.NthValue,
    # 数值
    exp.Abs, exp.Round, exp.Floor, exp.Ceil, exp.Pow, exp.Sqrt, exp.Sign,
    # 字符串
    exp.Lower, exp.Upper, exp.Trim, exp.Length, exp.Substring, exp.Concat, exp.Left, exp.Right,
    exp.Replace, exp.StrPosition, exp.Contains, exp.StartsWith, exp.SplitPart,
    # 日期
    exp.CurrentDate, exp.CurrentTimestamp, exp.TimestampTrunc, exp.DateTrunc, exp.Extract,
    exp.Year, exp.Month, exp.Day, exp.DateDiff, exp.DateAdd, exp.TimeToStr,
    # 条件与类型转换
    exp.Case, exp.If, exp.Coalesce, exp.Nullif, exp.Greatest, exp.Least, exp.Cast, exp.TryCast,
})

ALLOWED_NODES = ALLOWED_STRUCTURE | ALLOWED_OPERATORS | ALLOWED_FUNCTIONS

# 类型转换只放行基础标量类型:未知类型(如 INET、GEOMETRY)会触发 DuckDB 自动加载扩展。
ALLOWED_TYPES = frozenset({
    exp.DataType.Type.TINYINT, exp.DataType.Type.SMALLINT, exp.DataType.Type.INT,
    exp.DataType.Type.BIGINT, exp.DataType.Type.FLOAT, exp.DataType.Type.DOUBLE,
    exp.DataType.Type.DECIMAL, exp.DataType.Type.VARCHAR, exp.DataType.Type.TEXT,
    exp.DataType.Type.CHAR, exp.DataType.Type.BOOLEAN, exp.DataType.Type.DATE,
    exp.DataType.Type.TIMESTAMP, exp.DataType.Type.TIMESTAMPTZ, exp.DataType.Type.TIME,
    # sqlglot 30.x 的 DuckDB 方言把 TIMESTAMP(类型转换与字面量)解析成 TIMESTAMPNTZ,不放行会误拒全部时间戳转换。
    exp.DataType.Type.TIMESTAMPNTZ,
})

# Var(裸关键字)只允许出现在这些位置:日期单位、EXTRACT 字段、ORDER BY ALL。
_VAR_PARENTS = (exp.Interval, exp.Extract, exp.TimestampTrunc, exp.DateTrunc, exp.DateDiff, exp.DateAdd)

_TABLE_ARGS = frozenset({"this", "db", "catalog", "alias"})


class GatewayError(Exception):
    """网关拒绝或失败。code 是稳定的错误类别(小写下划线,对应《02》错误形状里的 code)。

    类别:input_too_large / too_complex / syntax_error / multiple_statements /
    statement_not_allowed / syntax_not_allowed / function_not_allowed /
    dataset_not_found / column_not_found / policy_error / internal_error。
    """

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Rewritten:
    """改写结果。sql 已带外层 LIMIT(max_rows + 1),执行方多取一行即可判断是否截断。"""

    sql: str
    max_rows: int
    datasets: tuple[str, ...]  # 本次引用的逻辑数据集(审计用)


@dataclass(frozen=True)
class _Dataset:
    key: str  # 逻辑名 <空间>.<名>,小写
    physical: str  # 物理表名,可带库名
    exposed: tuple[tuple[str, str, str | None], ...]  # (列名, 规则 visible|masked, 脱敏方式)
    types: dict[str, str]
    row_filter: exp.Expression | None


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------

def rewrite(sql: str, catalog: dict, policy: dict, *, max_rows: int = DEFAULT_MAX_ROWS) -> Rewritten:
    """把用户 SQL 改写为按权限过滤后的 SQL。

    参数:
        sql: 用户 SQL 文本(DuckDB 方言),只允许一条只读查询。
        catalog: 逻辑数据集目录 {"<空间>.<名>": {"table": 物理表名, "columns": {列名: 类型}}}。
        policy: 主体策略 {"user": {...}, "datasets": {"<空间>.<名>": {"query": bool,
                "row_filter": 条件树|None, "columns": {列名: {"rule": visible|masked|hidden, "mask": ...}}}}}。
                未在 columns 里出现的列按 visible 处理。
        max_rows: 返回行数上限;改写结果的外层 LIMIT 为 max_rows + 1。
    返回:Rewritten。
    异常:GatewayError,code 见该类说明。未登记、不可查询的数据集一律报 dataset_not_found(同一措辞,
          不泄露「存在但无权」);隐藏列与真不存在的列同样报 column_not_found。
    """
    if max_rows < 1:
        raise GatewayError("policy_error", "max_rows 必须为正整数")
    try:
        root = _parse_single(sql)
        _check_allowed(root)
        datasets = _authorize(_resolve_tables(root), catalog, policy)
        root = _qualify_columns(root, datasets)
        _rewrite_tables(root, datasets)
        _apply_limit(root, max_rows)
        out = root.sql(dialect=DIALECT, identify=True, comments=False)
    except RecursionError as e:
        # 兜底:深嵌套在 sqlglot 递归处触发,按「过于复杂」拒绝,而不是让进程报未处理异常。
        raise GatewayError("too_complex", "查询嵌套过深") from e
    _verify_output(out, datasets)
    return Rewritten(out, max_rows, tuple(sorted(datasets)))


def execute(con, rewritten: Rewritten) -> tuple[list[str], list[tuple], bool]:
    """执行改写后的 SQL,返回 (列名, 行, 是否截断)。只取 max_rows 行,多出的一行用来判截断。"""
    cur = con.execute(rewritten.sql)
    columns = [d[0] for d in cur.description]
    rows = cur.fetchall()
    truncated = len(rows) > rewritten.max_rows
    return columns, rows[: rewritten.max_rows], truncated


# ---------------------------------------------------------------------------
# 1. 解析
# ---------------------------------------------------------------------------

def _parse_single(sql: str) -> exp.Expression:
    if not isinstance(sql, str):
        raise GatewayError("syntax_error", "SQL 必须是字符串")
    if len(sql) > MAX_SQL_CHARS:
        raise GatewayError("input_too_large", f"SQL 长度 {len(sql)} 超过上限 {MAX_SQL_CHARS}")
    if "\x00" in sql:
        # 空字符在 sqlglot 里会被当成标识符的一部分,在下游各层语义不一,系统边界直接拒绝。
        raise GatewayError("syntax_error", "SQL 含空字符")
    dialect = Dialect.get_or_raise(DIALECT)
    try:
        tokens = dialect.tokenize(sql)
    except TokenError as e:
        raise GatewayError("syntax_error", f"无法分词:{_first_line(e)}") from e
    # 先按括号深度挡掉深嵌套:sqlglot 解析器是递归下降,太深会先撞 Python 递归上限。
    depth = 0
    for tok in tokens:
        if tok.token_type in (TokenType.L_PAREN, TokenType.L_BRACKET, TokenType.L_BRACE):
            depth += 1
            if depth > MAX_PAREN_DEPTH:
                raise GatewayError("too_complex", f"括号嵌套超过 {MAX_PAREN_DEPTH} 层")
        elif tok.token_type in (TokenType.R_PAREN, TokenType.R_BRACKET, TokenType.R_BRACE):
            depth -= 1
    try:
        statements = [s for s in dialect.parser().parse(tokens, sql) if s is not None]
    except ParseError as e:
        # sqlglot 坑:解析器自己捕获 Python 递归超限,改抛 ParseError(NOT/负号/CASE 约百层即触发)。
        if "Maximum recursion depth" in str(e):
            raise GatewayError("too_complex", "查询嵌套过深") from e
        raise GatewayError("syntax_error", f"无法解析:{_first_line(e)}") from e
    if not statements:
        raise GatewayError("syntax_error", "没有可执行的语句")
    if len(statements) > 1:
        raise GatewayError("multiple_statements", f"只允许一条语句,收到 {len(statements)} 条")
    root = statements[0]
    # 整条查询外面套了一层括号时剥掉,其余形态不动。
    while isinstance(root, exp.Subquery) and not any(v for k, v in root.args.items() if k != "this"):
        root = root.this
    if not isinstance(root, ALLOWED_ROOTS):
        raise GatewayError("statement_not_allowed", f"只允许只读查询,收到 {type(root).__name__}")
    return root


def _first_line(e: Exception) -> str:
    return str(e).splitlines()[0] if str(e) else type(e).__name__


# ---------------------------------------------------------------------------
# 2. 语法白名单
# ---------------------------------------------------------------------------

def _check_allowed(root: exp.Expression) -> None:
    stack = [(root, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > MAX_AST_DEPTH:
            raise GatewayError("too_complex", f"语法树深度超过 {MAX_AST_DEPTH}")
        _check_node(node)
        stack.extend((child, depth + 1) for child in node.iter_expressions())


def _check_node(node: exp.Expression) -> None:
    kind = type(node)
    if kind not in ALLOWED_NODES:
        if isinstance(node, exp.Func):
            name = node.name if isinstance(node, exp.Anonymous) else node.sql_name()
            raise GatewayError("function_not_allowed", f"函数不在白名单:{name.lower()}")
        raise GatewayError("syntax_not_allowed", f"语法不在白名单:{kind.__name__}")
    if kind is exp.Table:
        if isinstance(node.this, exp.Func):  # 表函数:read_csv、glob、query、duckdb_tables 等
            func = node.this
            name = func.name if isinstance(func, exp.Anonymous) else func.sql_name()
            raise GatewayError("function_not_allowed", f"函数不在白名单:{name.lower()}")
        extra = sorted(k for k, v in node.args.items() if v and k not in _TABLE_ARGS)
        if not isinstance(node.this, exp.Identifier) or extra:
            raise GatewayError("syntax_not_allowed", f"表引用只允许「[空间.]名 [AS 别名]」:{node.sql(DIALECT)}")
    elif kind is exp.Star:
        if any(node.args.values()):
            raise GatewayError("syntax_not_allowed", "不支持 * EXCLUDE/REPLACE/RENAME")
    elif kind is exp.With:
        if node.args.get("recursive"):
            raise GatewayError("syntax_not_allowed", "不支持递归 CTE")
    elif kind in (exp.Limit, exp.Offset):
        value = node.expression
        if not (isinstance(value, exp.Literal) and not value.is_string and value.this.isdigit()):
            raise GatewayError("syntax_not_allowed", "LIMIT/OFFSET 只允许非负整数字面量")
    elif kind is exp.DataType:
        if node.this not in ALLOWED_TYPES:
            raise GatewayError("syntax_not_allowed", f"类型不在白名单:{node.sql(DIALECT)}")
    elif kind is exp.Var:
        parent = node.parent
        order_by_all = isinstance(parent, exp.Ordered) and node.name.upper() == "ALL"
        if not (isinstance(parent, _VAR_PARENTS) or order_by_all):
            raise GatewayError("syntax_not_allowed", f"不支持的关键字:{node.name}")


# ---------------------------------------------------------------------------
# 3. 名称解析与授权
# ---------------------------------------------------------------------------

def _resolve_tables(root: exp.Expression) -> list[tuple[exp.Table, exp.CTE | None]]:
    """返回每个表引用及其指向的 CTE(基表为 None)。CTE 可见范围按 sqlglot 作用域判断。"""
    refs: list[tuple[exp.Table, exp.CTE | None]] = []
    try:
        scopes = list(traverse_scope(root))
    except OptimizeError as e:
        raise GatewayError("syntax_not_allowed", f"无法确定作用域:{_first_line(e)}") from e
    for scope in scopes:
        for table in scope.tables:
            source = scope.sources.get(table.alias_or_name)
            cte = source.expression.parent if isinstance(source, Scope) else None
            if cte is not None and not isinstance(cte, exp.CTE):
                raise GatewayError("internal_error", f"表引用指向非 CTE 作用域:{table.sql(DIALECT)}")
            refs.append((table, cte))
    # 防御:作用域遍历必须覆盖树上每一个表引用,漏一个就拒绝,不让它原样流到 DuckDB。
    covered = {id(t) for t, _ in refs}
    for table in root.find_all(exp.Table):
        if id(table) not in covered:
            raise GatewayError("syntax_not_allowed", f"无法确定表引用的作用域:{table.sql(DIALECT)}")
    return refs


def _authorize(refs, catalog: dict, policy: dict) -> dict[str, _Dataset]:
    datasets: dict[str, _Dataset] = {}
    for table, cte in refs:
        if cte is not None:
            continue
        written = table.sql(DIALECT)
        # 基表必须写成「空间.名」;一段名(含物理表名)与三段名(跨库、跨租户)一律视为不存在。
        if table.args.get("catalog") or not table.args.get("db"):
            raise GatewayError("dataset_not_found", f"数据集不存在:{written}")
        # DuckDB 标识符(含加引号的)大小写不敏感,这里与之对齐;只做 lower,不做 Unicode 归一化,
        # 同形字、全角字、零宽字符因此都对不上目录,按不存在处理。
        key = f"{table.db.lower()}.{table.name.lower()}"
        if key not in datasets:
            datasets[key] = _load_dataset(key, written, catalog, policy)
    return datasets


def _load_dataset(key: str, written: str, catalog: dict, policy: dict) -> _Dataset:
    entry = catalog.get(key)
    grant = policy.get("datasets", {}).get(key)
    if entry is None or grant is None or grant.get("query") is not True:
        raise GatewayError("dataset_not_found", f"数据集不存在:{written}")
    columns: dict[str, str] = {c.lower(): t for c, t in entry["columns"].items()}
    rules = {c.lower(): r for c, r in (grant.get("columns") or {}).items()}
    unknown = sorted(set(rules) - set(columns))
    if unknown:
        # 策略里写错列名会让本该隐藏的列变成可见,必须显式报错。
        raise GatewayError("policy_error", f"{key} 的列规则引用了不存在的列:{unknown}")
    exposed = []
    for col in columns:
        rule = rules.get(col, {"rule": "visible"})
        kind = rule.get("rule")
        if kind == "hidden":
            continue
        if kind == "visible":
            exposed.append((col, "visible", None))
        elif kind == "masked":
            if rule.get("mask") not in _MASKS:
                raise GatewayError("policy_error", f"{key}.{col} 的脱敏方式未知:{rule.get('mask')}")
            exposed.append((col, "masked", rule["mask"]))
        else:
            raise GatewayError("policy_error", f"{key}.{col} 的列规则未知:{kind}")
    if not exposed:
        raise GatewayError("dataset_not_found", f"数据集不存在:{written}")
    row_filter = grant.get("row_filter")
    built = None
    if row_filter is not None:
        built = _build_filter(row_filter, columns, policy.get("user", {}), key)
    return _Dataset(key, entry["table"], tuple(exposed), columns, built)


# ---------------------------------------------------------------------------
# 4. 列校验(借 sqlglot qualify,补一道它漏掉的检查)
# ---------------------------------------------------------------------------

_COLUMN_ERRORS = (
    re.compile(r"Column '(.+?)' could not be resolved"),
    re.compile(r"Unknown column: (\S+)"),
    re.compile(r"Cannot automatically join: (\S+)"),
)


def _qualify_columns(root: exp.Expression, datasets: dict[str, _Dataset]) -> exp.Expression:
    schema: dict = {}
    for ds in datasets.values():
        space, name = ds.key.split(".", 1)
        schema.setdefault(space, {})[name] = {
            col: ("VARCHAR" if rule == "masked" else ds.types[col]) for col, rule, _ in ds.exposed
        }
    try:
        root = qualify(root, dialect=DIALECT, schema=schema, validate_qualify_columns=True, identify=True)
    except OptimizeError as e:
        text = str(e)
        for pattern in _COLUMN_ERRORS:
            m = pattern.search(text)
            if m:
                raise GatewayError("column_not_found", f"列不存在:{m.group(1)}") from e
        raise GatewayError("syntax_not_allowed", f"无法解析的查询结构:{_first_line(e)}") from e
    # sqlglot 坑 1:qualify 会引入新节点类型。例如 DuckDB 允许把表别名当整行结构体取出(SELECT o FROM t o),
    #   qualify 把 o 改写成 TableColumn。所以白名单要在 qualify 之后的树上再查一遍。
    _check_allowed(root)
    # sqlglot 坑 2:HAVING 聚合里的未知列(如 HAVING max(不存在的列))qualify 不报错、原样保留为未限定列。
    # qualify 之后,合法的未限定列只剩「引用本层 SELECT 别名」一种,其余一律按列不存在处理。
    for col in root.find_all(exp.Column):
        if col.table or isinstance(col.this, exp.Star):
            continue
        query = col.find_ancestor(exp.Select, exp.SetOperation)
        names = {n.lower() for n in query.named_selects} if query is not None else set()
        if col.name.lower() not in names:
            raise GatewayError("column_not_found", f"列不存在:{col.name}")
    return root


# ---------------------------------------------------------------------------
# 5. 改写:基表 → 安全派生表;CTE 改名
# ---------------------------------------------------------------------------

def _rewrite_tables(root: exp.Expression, datasets: dict[str, _Dataset]) -> None:
    refs = _resolve_tables(root)  # qualify 会重建部分节点,在新树上重新解析
    cte_names = {id(cte): f"{_CTE_PREFIX}{i}" for i, cte in enumerate(root.find_all(exp.CTE))}
    for table, cte in refs:
        if cte is not None:
            table.set("this", exp.to_identifier(cte_names[id(cte)]))
            continue
        ds = datasets[f"{table.db.lower()}.{table.name.lower()}"]
        alias = table.args.get("alias") or exp.TableAlias(this=exp.to_identifier(table.name))
        table.replace(exp.Subquery(this=_safe_select(ds), alias=alias.copy()))
    for cte in root.find_all(exp.CTE):
        cte.args["alias"].set("this", exp.to_identifier(cte_names[id(cte)]))


def _safe_select(ds: _Dataset) -> exp.Select:
    projections = []
    for col, rule, mask in ds.exposed:
        ref = exp.column(col, table=_SRC_ALIAS)
        value = ref if rule == "visible" else _MASKS[mask](ref)
        projections.append(exp.alias_(value, col))
    select = exp.select(*projections).from_(exp.alias_(exp.to_table(ds.physical), _SRC_ALIAS, table=True))
    if ds.row_filter is not None:
        select = select.where(ds.row_filter.copy())
    return select


def _mask_phone(col: exp.Expression) -> exp.Expression:
    # 手机号 13800001234 → 138****1234;不足 11 位整体替换,避免短值被「前 3 + 后 4」拼回原值。
    text = exp.cast(col, "VARCHAR")
    return exp.Case(
        ifs=[
            exp.If(this=exp.Is(this=text.copy(), expression=exp.Null()), true=exp.Null()),
            exp.If(
                this=exp.GTE(this=exp.Length(this=text.copy()), expression=exp.Literal.number(11)),
                true=exp.Concat(expressions=[
                    exp.Left(this=text.copy(), expression=exp.Literal.number(3)),
                    exp.Literal.string("****"),
                    exp.Right(this=text.copy(), expression=exp.Literal.number(4)),
                ]),
            ),
        ],
        default=exp.Literal.string("****"),
    )


def _mask_full(col: exp.Expression) -> exp.Expression:
    return exp.Case(
        ifs=[exp.If(this=exp.Is(this=col, expression=exp.Null()), true=exp.Null())],
        default=exp.Literal.string("****"),
    )


_MASKS = {"phone": _mask_phone, "full": _mask_full}


# ---------------------------------------------------------------------------
# 6. 行过滤:JSON 条件树 → 安全字面量 SQL(只经 AST 构造,不拼字符串)
# ---------------------------------------------------------------------------

_COMPARE = {"=": exp.EQ, "!=": exp.NEQ, "<": exp.LT, "<=": exp.LTE, ">": exp.GT, ">=": exp.GTE}


def _build_filter(node, columns: dict, user: dict, key: str) -> exp.Expression:
    """条件树语法:{"and": [..]} | {"or": [..]} | {"not": 条件} |
    {"column": 列, "op": = != < <= > >= in not_in is_null is_not_null, "value": 字面量 | "$user.路径" | 列表}。
    """
    if not isinstance(node, dict):
        raise GatewayError("policy_error", f"{key} 行过滤节点必须是对象")
    if "and" in node or "or" in node:
        op = "and" if "and" in node else "or"
        parts = node[op]
        if not isinstance(parts, list) or not parts:
            raise GatewayError("policy_error", f"{key} 行过滤 {op} 需要非空列表")
        built = [_build_filter(p, columns, user, key) for p in parts]
        return exp.and_(*built) if op == "and" else exp.or_(*built)
    if "not" in node:
        return exp.not_(_build_filter(node["not"], columns, user, key))
    col_name = str(node.get("column", "")).lower()
    if col_name not in columns:
        raise GatewayError("policy_error", f"{key} 行过滤引用了不存在的列:{node.get('column')}")
    col = exp.column(col_name, table=_SRC_ALIAS)
    op = node.get("op")
    if op == "is_null":
        return exp.Is(this=col, expression=exp.Null())
    if op == "is_not_null":
        return exp.not_(exp.Is(this=col, expression=exp.Null()))
    value = _resolve_value(node.get("value"), user, key)
    if op in _COMPARE:
        if isinstance(value, list):
            raise GatewayError("policy_error", f"{key} 行过滤 {op} 不能比较列表")
        return _COMPARE[op](this=col, expression=_literal(value, key))
    if op in ("in", "not_in"):
        values = value if isinstance(value, list) else [value]
        # 空列表 = 一行都不给(例如用户没有任何角色),失败时偏向少给。
        cond = exp.In(this=col, expressions=[_literal(v, key) for v in values]) if values else exp.false()
        return cond if op == "in" else exp.not_(cond)
    raise GatewayError("policy_error", f"{key} 行过滤运算符未知:{op}")


def _resolve_value(value, user: dict, key: str):
    if isinstance(value, str) and value.startswith("$"):
        if not value.startswith("$user."):
            raise GatewayError("policy_error", f"{key} 行过滤变量只支持 $user.*:{value}")
        current = user
        for part in value[len("$user."):].split("."):
            if not isinstance(current, dict) or part not in current:
                # 变量缺失时拒绝查询,而不是当成空值放行。
                raise GatewayError("policy_error", f"{key} 行过滤变量缺失:{value}")
            current = current[part]
        return current
    return value


def _literal(value, key: str) -> exp.Expression:
    if isinstance(value, bool):
        return exp.Boolean(this=value)
    if isinstance(value, int):
        return exp.Literal.number(value)
    if isinstance(value, float) and math.isfinite(value):
        return exp.Literal.number(repr(value))
    if isinstance(value, str):
        if "\x00" in value:
            raise GatewayError("policy_error", f"{key} 行过滤取值含空字符")
        return exp.Literal.string(value)  # 由 sqlglot 生成器负责转义单引号
    raise GatewayError("policy_error", f"{key} 行过滤取值类型不支持:{type(value).__name__}")


# ---------------------------------------------------------------------------
# 7. LIMIT 与输出自检
# ---------------------------------------------------------------------------

def _apply_limit(root: exp.Expression, max_rows: int) -> None:
    cap = max_rows + 1
    limit = root.args.get("limit")
    if limit is None:
        root.set("limit", exp.Limit(expression=exp.Literal.number(cap)))
    elif int(limit.expression.this) > cap:
        limit.set("expression", exp.Literal.number(cap))


def _verify_output(sql: str, datasets: dict[str, _Dataset]) -> None:
    """重新解析输出:表引用只能是「别名为 __src 的物理表」或网关生成的 CTE 名。"""
    physical = {ds.physical.lower() for ds in datasets.values()}
    for table in sqlglot.parse_one(sql, dialect=DIALECT).find_all(exp.Table):
        name = ".".join(p.name for p in table.parts).lower()
        if name.startswith(_CTE_PREFIX) and not table.args.get("db"):
            continue
        if name in physical and table.alias == _SRC_ALIAS:
            continue
        raise GatewayError("internal_error", f"改写结果出现未受控的表引用:{table.sql(DIALECT)}")
