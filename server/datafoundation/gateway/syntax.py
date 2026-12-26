"""Pinned SQLGlot parser, exact AST allowlist and bounded literal series (07 §§16–17)."""

from __future__ import annotations

import re
from calendar import monthrange
from datetime import datetime, timedelta
from typing import cast

from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import ParseError, TokenError
from sqlglot.tokenizer_core import TokenType

DIALECT = "duckdb"

# 体量上限:挡住超长输入与深嵌套。数值是实测用初值,依据见 RESULT.md「深度与长度」。
# 深度上限主要用于控制改写耗时:sqlglot 处理 N 层左深链(AND 链、UNION 链)耗时随 N 超线性增长。
MAX_SQL_CHARS = 100_000
MAX_PAREN_DEPTH = 32
MAX_AST_DEPTH = 128


# ---------------------------------------------------------------------------
# 语法白名单(可直接给网关规范引用;清单在 RESULT.md 有一份人读版)
# ---------------------------------------------------------------------------

ALLOWED_ROOTS = (exp.Select, exp.Union, exp.Intersect, exp.Except)

ALLOWED_STRUCTURE = frozenset(
    {
        exp.Select,
        exp.Union,
        exp.Intersect,
        exp.Except,
        exp.Subquery,
        exp.From,
        exp.Join,
        exp.Where,
        exp.Group,
        exp.Having,
        exp.Qualify,
        exp.Order,
        exp.Ordered,
        exp.Limit,
        exp.Offset,
        exp.Distinct,
        exp.With,
        exp.CTE,
        exp.Table,
        exp.TableAlias,
        exp.Alias,
        exp.Identifier,
        exp.Column,
        exp.Star,
        exp.Literal,
        exp.Null,
        exp.Boolean,
        exp.Paren,
        exp.Window,
        exp.WindowSpec,
        exp.Filter,
        exp.DataType,
        exp.DataTypeParam,
        exp.Interval,
        exp.Var,
    }
)

ALLOWED_OPERATORS = frozenset(
    {
        exp.EQ,
        exp.NEQ,
        exp.GT,
        exp.GTE,
        exp.LT,
        exp.LTE,
        exp.NullSafeEQ,
        exp.NullSafeNEQ,
        exp.And,
        exp.Or,
        exp.Not,
        exp.Is,
        exp.In,
        exp.Between,
        exp.Exists,
        exp.Like,
        exp.ILike,
        exp.Add,
        exp.Sub,
        exp.Mul,
        exp.Div,
        exp.Mod,
        exp.Neg,
        exp.DPipe,
        exp.AtTimeZone,
    }
)

ALLOWED_FUNCTIONS = frozenset(
    {
        # 聚合
        exp.Count,
        exp.Sum,
        exp.Avg,
        exp.Min,
        exp.Max,
        exp.CountIf,
        exp.Stddev,
        exp.StddevPop,
        exp.StddevSamp,
        exp.Variance,
        exp.VariancePop,
        exp.Median,
        exp.ApproxDistinct,
        exp.AnyValue,
        # 窗口
        exp.RowNumber,
        exp.Rank,
        exp.DenseRank,
        exp.Ntile,
        exp.PercentRank,
        exp.CumeDist,
        exp.Lag,
        exp.Lead,
        exp.FirstValue,
        exp.LastValue,
        exp.NthValue,
        # 数值
        exp.Abs,
        exp.Round,
        exp.Floor,
        exp.Ceil,
        exp.Pow,
        exp.Sqrt,
        exp.Sign,
        # 字符串
        exp.Lower,
        exp.Upper,
        exp.Trim,
        exp.Length,
        exp.Substring,
        exp.Concat,
        exp.Left,
        exp.Right,
        exp.Replace,
        exp.StrPosition,
        exp.Contains,
        exp.StartsWith,
        exp.SplitPart,
        # 日期
        exp.CurrentDate,
        exp.CurrentTimestamp,
        exp.TimestampTrunc,
        exp.DateTrunc,
        exp.Extract,
        exp.Year,
        exp.Month,
        exp.Day,
        exp.DateDiff,
        exp.DateAdd,
        exp.TimeToStr,
        # 条件与类型转换
        exp.Case,
        exp.If,
        exp.Coalesce,
        exp.Nullif,
        exp.Greatest,
        exp.Least,
        exp.Cast,
        exp.TryCast,
        exp.PercentileCont,
        exp.GenerateSeries,
    }
)

ALLOWED_NODES = ALLOWED_STRUCTURE | ALLOWED_OPERATORS | ALLOWED_FUNCTIONS

# 类型转换只放行基础标量类型:未知类型(如 INET、GEOMETRY)会触发 DuckDB 自动加载扩展。
ALLOWED_TYPES = frozenset(
    {
        exp.DataType.Type.TINYINT,
        exp.DataType.Type.SMALLINT,
        exp.DataType.Type.INT,
        exp.DataType.Type.BIGINT,
        exp.DataType.Type.FLOAT,
        exp.DataType.Type.DOUBLE,
        exp.DataType.Type.DECIMAL,
        exp.DataType.Type.VARCHAR,
        exp.DataType.Type.TEXT,
        exp.DataType.Type.CHAR,
        exp.DataType.Type.BOOLEAN,
        exp.DataType.Type.DATE,
        exp.DataType.Type.TIMESTAMP,
        exp.DataType.Type.TIMESTAMPTZ,
        exp.DataType.Type.TIME,
        # DuckDB TIMESTAMP is parsed as TIMESTAMPNTZ.
        exp.DataType.Type.TIMESTAMPNTZ,
    }
)

# Var(裸关键字)只允许出现在这些位置:日期单位、EXTRACT 字段、ORDER BY ALL。
_VAR_PARENTS = (
    exp.Interval,
    exp.Extract,
    exp.TimestampTrunc,
    exp.DateTrunc,
    exp.DateDiff,
    exp.DateAdd,
)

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


# ---------------------------------------------------------------------------
# 1. 解析
# ---------------------------------------------------------------------------


def _parse_single(sql: str, *, result_ctes: frozenset[str] = frozenset()) -> exp.Expression:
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
    except TokenError:
        raise GatewayError("syntax_error", "SQL 分词失败") from None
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
        statements = [
            s for s in dialect.parser(error_message_context=0).parse(tokens, sql) if s is not None
        ]
    except ParseError as e:
        # sqlglot 坑:解析器自己捕获 Python 递归超限,改抛 ParseError(NOT/负号/CASE 约百层即触发)。
        if "Maximum recursion depth" in str(e):
            raise GatewayError("too_complex", "查询嵌套过深") from None
        raise GatewayError("syntax_error", "SQL 语法错误") from None
    if not statements:
        raise GatewayError("syntax_error", "没有可执行的语句")
    if len(statements) > 1:
        raise GatewayError("multiple_statements", f"只允许一条语句,收到 {len(statements)} 条")
    root = statements[0]
    # 整条查询外面套了一层括号时剥掉,其余形态不动。
    while isinstance(root, exp.Subquery) and not any(
        v for k, v in root.args.items() if k != "this"
    ):
        root = root.this
    if type(root) not in ALLOWED_ROOTS:
        raise GatewayError("statement_not_allowed", f"只允许只读查询,收到 {type(root).__name__}")
    if result_ctes:
        if any(not re.fullmatch(r"__df_result_r(?:[1-9]|1[0-9]|20)", name) for name in result_ctes):
            raise GatewayError("internal_error", "invalid generated result names")
        with_ = root.args.get("with_")
        if not isinstance(with_, exp.With) or not result_ctes <= {
            cte.alias.lower() for cte in with_.expressions
        }:
            raise GatewayError("internal_error", "generated result CTE unavailable")
    for identifier in root.find_all(exp.Identifier):
        if identifier.name.lower() in result_ctes:
            continue
        if (
            identifier.name.lower().startswith(("__df_", "__cte_", "__vis_", "__pull_"))
            or identifier.name.lower() == "__src"
        ):
            raise GatewayError("reserved_name", "保留标识符")
    return cast(exp.Expression, root)


def _first_line(e: Exception) -> str:
    return str(e).splitlines()[0] if str(e) else type(e).__name__


# ---------------------------------------------------------------------------
# 2. 语法白名单
# ---------------------------------------------------------------------------


def _check_allowed(root: exp.Expression) -> None:
    stack = [(root, 1)]
    count = 0
    while stack:
        count += 1
        if count > 20000:
            raise GatewayError("too_complex", "query node limit")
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
        if isinstance(node.this, exp.GenerateSeries):
            _check_series(node.this)
            if (
                node.args.get("db")
                or node.args.get("catalog")
                or any(v for k, v in node.args.items() if k not in _TABLE_ARGS)
            ):
                raise GatewayError("function_not_allowed", "invalid series table")
            return
        if isinstance(node.this, exp.Func):  # 表函数:read_csv、glob、query、duckdb_tables 等
            func = node.this
            name = func.name if isinstance(func, exp.Anonymous) else func.sql_name()
            raise GatewayError("function_not_allowed", f"函数不在白名单:{name.lower()}")
        extra = sorted(k for k, v in node.args.items() if v and k not in _TABLE_ARGS)
        if not isinstance(node.this, exp.Identifier) or extra:
            raise GatewayError("syntax_not_allowed", "表引用形态不支持")
    elif kind is exp.GenerateSeries:
        _check_series(node)
    elif kind is exp.Star:
        if any(node.args.values()):
            raise GatewayError("syntax_not_allowed", "不支持 * EXCLUDE/REPLACE/RENAME")
    elif kind is exp.With:
        if node.args.get("recursive"):
            raise GatewayError("syntax_not_allowed", "不支持递归 CTE")
    elif kind in (exp.Limit, exp.Offset):
        value = node.expression
        if not (
            isinstance(value, exp.Literal)
            and not value.is_string
            and value.this.isdigit()
            and len(value.this) <= 18
        ):
            raise GatewayError("syntax_not_allowed", "LIMIT/OFFSET 只允许非负整数字面量")
    elif kind is exp.DataType:
        if node.this not in ALLOWED_TYPES:
            raise GatewayError("syntax_not_allowed", "类型不在白名单")
    elif kind is exp.Var:
        parent = node.parent
        order_by_all = isinstance(parent, exp.Ordered) and node.name.upper() == "ALL"
        if not (
            isinstance(parent, _VAR_PARENTS)
            and node.name.upper()
            in {
                "YEAR",
                "QUARTER",
                "MONTH",
                "WEEK",
                "DAY",
                "HOUR",
                "MINUTE",
                "SECOND",
                "MILLISECOND",
                "MICROSECOND",
                "DOW",
                "DOY",
                "EPOCH",
                "ISODOW",
                "ISOYEAR",
                "CENTURY",
                "DECADE",
                "MILLENNIUM",
                "DAYOFWEEK",
                "DAYOFYEAR",
            }
            or order_by_all
        ):
            raise GatewayError("syntax_not_allowed", f"不支持的关键字:{node.name}")


MAX_SERIES_ROWS = 100_000


def _series_integer(node: exp.Expression | None) -> int:
    sign = -1 if isinstance(node, exp.Neg) else 1
    if isinstance(node, exp.Neg):
        node = node.this
    if (
        not isinstance(node, exp.Literal)
        or node.is_string
        or not node.this.isdigit()
        or len(node.this) > 18
    ):
        raise GatewayError("function_not_allowed", "series requires integer constant")
    return sign * int(node.this)


def _series_date(node: exp.Expression) -> datetime:
    if (
        not isinstance(node, exp.Cast)
        or not isinstance(node.this, exp.Literal)
        or not node.this.is_string
    ):
        raise GatewayError("function_not_allowed", "series requires date constant")
    target = node.to.this
    if target not in (
        exp.DataType.Type.DATE,
        exp.DataType.Type.TIMESTAMP,
        exp.DataType.Type.TIMESTAMPNTZ,
        exp.DataType.Type.TIMESTAMPTZ,
    ):
        raise GatewayError("function_not_allowed", "series requires date constant")
    try:
        raw = node.this.this
        dt = datetime.fromisoformat(raw)
        if target == exp.DataType.Type.DATE and not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw
        ):
            raise ValueError
        # Zoned series is pinned to UTC; reject offset-dependent month stepping.
        if target == exp.DataType.Type.TIMESTAMPTZ:
            if dt.tzinfo is None or dt.utcoffset() != timedelta(0):
                raise ValueError
        elif dt.tzinfo is not None:
            raise ValueError
        return dt
    except ValueError:
        raise GatewayError("function_not_allowed", "invalid date series") from None


def _check_series(node: exp.Expression) -> None:
    parent = node.parent
    if not isinstance(parent, exp.Table) or not isinstance(parent.parent, (exp.From, exp.Join)):
        raise GatewayError("function_not_allowed", "series only as table source")
    start, end, step = (node.args.get(k) for k in ("start", "end", "step"))
    exclusive = node.args.get("is_end_exclusive", False)
    if any(
        v for k, v in node.args.items() if k not in {"start", "end", "step", "is_end_exclusive"}
    ):
        raise GatewayError("function_not_allowed", "series shape unsupported")
    if isinstance(start, exp.Cast) and isinstance(end, exp.Cast) and isinstance(step, exp.Interval):
        first, last = _series_date(start), _series_date(end)
        val = step.this
        if not isinstance(val, exp.Literal) or not re.fullmatch(r"-?[0-9]{1,9}", str(val.this)):
            raise GatewayError("function_not_allowed", "invalid interval series")
        n = int(val.this)
        unit = step.unit.name.upper() if step.unit is not None else ""
        if n == 0 or (first.tzinfo is None) != (last.tzinfo is None):
            raise GatewayError("function_not_allowed", "invalid series direction")
        if (last - first).total_seconds() * n < 0:
            raise GatewayError("function_not_allowed", "invalid series direction")
        if unit in {"MINUTE", "HOUR", "DAY", "WEEK"}:
            seconds = {"MINUTE": 60, "HOUR": 3600, "DAY": 86400, "WEEK": 604800}[unit] * abs(n)
            distance = abs((last - first).total_seconds())
            count = int(distance // seconds) + (0 if exclusive and distance % seconds == 0 else 1)
        elif unit in {"MONTH", "QUARTER", "YEAR"}:
            # Exact calendar stepping; at most 100001 iterations.
            stride = n * {"MONTH": 1, "QUARTER": 3, "YEAR": 12}[unit]
            cursor = first
            count = 0
            try:
                while (cursor < last if n > 0 else cursor > last) or (
                    not exclusive and cursor == last
                ):
                    count += 1
                    if count > MAX_SERIES_ROWS:
                        break
                    index = cursor.year * 12 + cursor.month - 1 + stride
                    y, m = divmod(index, 12)
                    cursor = cursor.replace(
                        year=y, month=m + 1, day=min(cursor.day, monthrange(y, m + 1)[1])
                    )
            except (ValueError, OverflowError):
                raise GatewayError("function_not_allowed", "invalid series calendar") from None
        else:
            raise GatewayError("function_not_allowed", "invalid interval unit")
    else:
        first_i, last_i = _series_integer(start), _series_integer(end)
        delta = _series_integer(step) if step is not None else 1
        distance = last_i - first_i
        if delta == 0 or distance * delta < 0:
            raise GatewayError("function_not_allowed", "invalid series direction")
        count = abs(distance) // abs(delta) + (0 if exclusive and distance % delta == 0 else 1)
    if count > MAX_SERIES_ROWS:
        raise GatewayError("too_complex", "series row limit")
