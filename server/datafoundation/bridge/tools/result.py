"""Bounded MCP result envelope; no raw upstream errors or arbitrary metadata."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from datafoundation.api.errors import error_body


@dataclass(frozen=True)
class Output:
    text: str
    datasets: tuple[UUID, ...] = ()
    columns: tuple[str, ...] = ()
    rows: tuple[tuple[object, ...], ...] = ()
    total: int = 0
    preview: dict[str, Any] | None = None
    clarification: bool = False
    truncated: bool = False
    truncated_by: str | None = None
    result_code: str | None = None


class ToolError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


ERRORS = {
    "bad_request": "参数有误，请检查工具说明后重试。",
    "dataset_not_found": "没有找到数据集，或你没有权限查看。",
    "dataset_query_forbidden": "你没有查询该数据集的权限。",
    "tenant_suspended": "数据基座未开通或已暂停。",
    "unauthorized": "成员不可用，或你没有权限。",
    "org_snapshot_stale": "组织权限信息暂时不可用，请稍后重试。",
    "zens_unavailable": "可见范围暂时不可用，请稍后重试。",
    "too_many_requests": "调用太频繁，请稍后再试。",
    "query_timeout": "操作超时，请稍后重试。",
    "action_not_found": "没有找到动作，或你没有权限发起。",
    "action_params_invalid": "动作参数有误，请核对后重试。",
    "action_disabled": "动作尚不可用。",
    "source_unreachable": "数据源暂时不可用。",
    "source_disabled": "数据源已停用。",
    "permission_denied": "你没有该操作的权限。",
    "column_not_found": "列不存在或你没有权限查看。",
    "syntax_error": "SQL 存在语法错误，请修改后重试。",
    "multiple_statements": "一次只能执行一条查询。",
    "statement_not_allowed": "只允许 SELECT 或 WITH 查询。",
    "syntax_not_allowed": "查询含不支持的语法。",
    "function_not_allowed": "查询含不支持的函数。",
    "reserved_name": "查询使用了保留名称。",
    "input_too_large": "查询过长，请拆成几步。",
    "too_complex": "查询过于复杂，请拆成几步。",
    "query_invalid": "查询有误，请核对表名、列名和类型。",
    "query_runtime_error": "查询执行失败，请核对类型和条件。",
    "required_filter_missing": "查询缺少必要过滤条件。",
    "cross_source_too_large": "跨源查询范围过大，请缩小范围。",
    "query_resource_exceeded": "查询占用资源过多，请缩小范围。",
    "query_canceled": "查询已取消。",
    "engine_busy": "查询排队过久，请稍后重试。",
    "api_dataset_not_queryable": "接口数据集不能直接写进 SQL。",
    "api_params_invalid": "接口参数有误，请核对数据集说明。",
    "http_upstream_error": "客户系统暂时未返回合格结果。",
    "upstream_timeout": "客户系统接口超时。",
    "source_busy": "客户系统暂时繁忙。",
    "policy_error": "数据权限暂不可判定，请稍后重试。",
    "inherit_set_too_large": "可见范围过大，请缩小查询。",
}


def error(code: str) -> dict[str, Any]:
    if code not in ERRORS:
        raise ValueError("unknown business error")
    message = ERRORS[code]
    return {
        "content": [{"type": "text", "text": message}],
        "isError": True,
        "structuredContent": error_body(code, message),
    }


def _size(value: Any) -> int:
    return len(
        json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    )


def _cell(value: object) -> object:
    if value is None or type(value) in {bool, int}:
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    if isinstance(value, str):
        return value[:2000]
    raise ValueError("invalid result cell")


def _preview(raw: dict[str, Any]) -> dict[str, Any]:
    allowed = {"ref", "summary", "affected_rows", "columns", "rows", "irreversible", "expires_at"}
    if set(raw) != allowed:
        raise ValueError("invalid preview shape")
    if not isinstance(raw["ref"], str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", raw["ref"]):
        raise ValueError("invalid preview reference")
    if not isinstance(raw["summary"], str) or not 1 <= len(raw["summary"]) <= 200:
        raise ValueError("invalid preview summary")
    n = raw["affected_rows"]
    if n is not None and (type(n) is not int or n < 0):
        raise ValueError("invalid affected rows")
    if type(raw["irreversible"]) is not bool:
        raise ValueError("invalid preview")
    if (
        not isinstance(raw["expires_at"], str)
        or datetime.fromisoformat(raw["expires_at"]).tzinfo is None
    ):
        raise ValueError("invalid expiry")
    cols, rows = raw["columns"], raw["rows"]
    if (
        not isinstance(cols, list)
        or len(cols) > 12
        or not all(isinstance(c, str) and 1 <= len(c) <= 40 for c in cols)
    ):
        raise ValueError("invalid preview columns")
    if (
        not isinstance(rows, list)
        or len(rows) > 20
        or any(not isinstance(r, list) or len(r) != len(cols) for r in rows)
    ):
        raise ValueError("invalid preview rows")
    return {**raw, "rows": [[_cell(c) for c in r] for r in rows]}


def _sql_result(output: Output) -> dict[str, Any]:
    if (
        not output.columns
        or len(output.columns) > 200
        or any(not isinstance(c, str) or len(c) > 200 for c in output.columns)
    ):
        raise ValueError("invalid result columns")
    if type(output.total) is not int or output.total < len(output.rows):
        raise ValueError("invalid total")
    rows: list[list[object]] = []
    for row in output.rows[:200]:
        if len(row) != len(output.columns):
            raise ValueError("invalid result row")
        rows.append([_cell(c) for c in row])

    source_truncated = output.truncated or output.total > len(output.rows)
    row_bound: int | None = None
    if output.truncated and output.truncated_by == "rows" and output.rows:
        row_bound = len(output.rows)
    elif len(output.rows) > 200:
        row_bound = 200

    def assemble(count: int, width: int) -> dict[str, Any]:
        omitted = len(output.columns) - width
        truncated = source_truncated or count < len(output.rows) or omitted > 0
        identifier = f"结果编号 {output.result_code} · " if output.result_code else ""
        heading = f"【df__sql_query 结果】{identifier}"
        if truncated:
            if row_bound is not None:
                heading += f"超过 {row_bound} 行 · "
            heading += f"表格给出前 {count} 行(已截断)"
        else:
            heading += f"共 {count} 行 · 表格给出 {count} 行"
        lines = [heading]
        if truncated:
            lines.append("结果已截断。")
        if omitted:
            lines.append(f"另有 {omitted} 列未在表格中给出。")
        # Retain the original text ceiling, including its permission and result notices.
        lines.append(output.text[:4000])
        table: dict[str, Any] = {
            "columns": list(output.columns[:width]),
            "rows": [row[:width] for row in rows[:count]],
        }
        if not truncated:
            table["total"] = count
        return {
            "content": [{"type": "text", "text": "\n".join(lines)}],
            "isError": False,
            "structuredContent": table,
        }

    def fits(payload: dict[str, Any]) -> bool:
        text = payload["content"][0]["text"]
        table = payload["structuredContent"]
        return _size({"text": text, "table": table}) <= 30000 and _size(payload) <= 32768

    width = min(len(output.columns), 50)
    payload = assemble(len(rows), width)
    if fits(payload):
        return payload
    if width > 30 and not fits(assemble(min(1, len(rows)), width)):
        width = 30
    if not fits(assemble(0, width)):
        raise ValueError("result budget exceeded")
    low, high = 0, len(rows)
    while low < high:
        middle = (low + high + 1) // 2
        if fits(assemble(middle, width)):
            low = middle
        else:
            high = middle - 1
    return assemble(low, width)


def render(name: str, output: Output) -> dict[str, Any]:
    if not isinstance(output.text, str):
        raise ValueError("invalid text")
    payload: dict[str, Any] = {
        "content": [{"type": "text", "text": output.text[:4000]}],
        "isError": False,
    }
    if name == "action_propose":
        if output.preview is None:
            raise ValueError("missing action preview")
        payload["_meta"] = {"zens/preview": _preview(output.preview)}
    elif output.preview is not None:
        raise ValueError("unexpected action preview")
    if output.clarification:
        if name != "api_fetch" or output.columns or output.rows or output.total:
            raise ValueError("invalid clarification")
    elif name == "sql_query":
        return _sql_result(output)
    elif name == "api_fetch":
        if (
            not output.columns
            or len(output.columns) > 200
            or any(not isinstance(c, str) or len(c) > 200 for c in output.columns)
        ):
            raise ValueError("invalid result columns")
        if type(output.total) is not int or output.total < len(output.rows):
            raise ValueError("invalid total")
        rows: list[list[object]] = []
        table = {"columns": list(output.columns), "rows": rows, "total": output.total}
        payload["structuredContent"] = table
        for row in output.rows[:200]:
            if len(row) != len(output.columns):
                raise ValueError("invalid result row")
            rows.append([_cell(c) for c in row])
            if _size(payload) > 31000:
                rows.pop()
                break
        if len(rows) < output.total:
            payload["content"][0]["text"] += "（结果已截断）"
    elif output.columns or output.rows or output.total:
        raise ValueError("unexpected table")
    if _size(payload) > 32768:
        raise ValueError("result budget exceeded")
    return payload
