"""Pure presentation of already-returned SQL DTOs, not native/MCP or full 11-05.

The recorded service returns a fixed legitimate QueryResult without executing
SQL, loading a dataset, checking permissions, or making a model/network call.
The hypothetical wide source has 5,000 rows; only its allowed 200-row gateway
projection reaches the original adapter and renderer.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import Any, cast
from uuid import UUID

import pytest

from datafoundation.bridge.tools.readers import SqlQuery
from datafoundation.bridge.tools.result import Output, render
from datafoundation.bridge.tools.service import Caller
from datafoundation.gateway.agent import AgentCaller
from datafoundation.gateway.service import QueryLimits, QueryResult, QueryService

_SQL = "SELECT * FROM raw.c64_sample"
_PURPOSE = "核对已返回查询的展示"
_CALLER = Caller(
    tenant=UUID("c6400000-0000-4000-8000-000000000001"),
    installation=UUID("c6400000-0000-4000-8000-000000000002"),
    user=UUID("c6400000-0000-4000-8000-000000000003"),
    turn=UUID("c6400000-0000-4000-8000-000000000004"),
    request=UUID("c6400000-0000-4000-8000-000000000005"),
    name="sql_query",
    zens_id="c64-display-request",
    agent="c64-display",
    version=1,
    scope=frozenset({"openid"}),
    exp=2_000_000_000,
    client_id=UUID("c6400000-0000-4000-8000-000000000006"),
)
_DATASET = UUID("c6400000-0000-4000-8000-000000000007")
_QUERY = UUID("c6400000-0000-4000-8000-000000000008")
_WIDE_COLUMNS = ("seq", *(f"field_{n:02d}" for n in range(1, 8)))


class ReturnedResult:
    """Record the one normal adapter call and return only the supplied DTO."""

    def __init__(self, result: QueryResult) -> None:
        self.result = result
        self.calls: list[tuple[AgentCaller, str, QueryLimits, object | None]] = []

    async def execute_agent(
        self,
        caller: AgentCaller,
        sql: str,
        *,
        limits: QueryLimits,
        visibility: object | None = None,
    ) -> QueryResult:
        self.calls.append((caller, sql, limits, visibility))
        return self.result


def _size(value: object) -> int:
    return len(
        json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    )


def _result(
    columns: tuple[str, ...],
    rows: tuple[tuple[object, ...], ...],
    *,
    truncated: bool = False,
    reason: str | None = None,
    result_code: str | None = "r1",
    source_changed: bool = False,
) -> QueryResult:
    assert all(len(row) == len(columns) for row in rows)
    return QueryResult(
        query_id=_QUERY,
        columns=tuple(
            {"name": name, "type": "BIGINT" if name == "seq" else "VARCHAR", "masked": False}
            for name in columns
        ),
        rows=rows,
        row_count=len(rows),
        truncated=truncated,
        truncated_by=reason,
        elapsed_ms=3,
        applied={
            "filtered": False,
            "summary": "",
            "datasets": [{"name": "raw.c64_sample", "row_filtered": False, "masked_columns": []}],
        },
        result_code=result_code,
        dataset_ids=(_DATASET,),
        source_changed=source_changed,
    )


def _old_reader_body(result: QueryResult) -> str:
    text = f"查询目的：{_PURPOSE}。\n已按你的权限计算:涉及的数据没有行过滤或脱敏。\n"
    if result.truncated:
        text += "网关结果已截断；此处行数不是完整结果总数。"
    if result.source_changed:
        text += "注意：此前结果的来源数据在此期间已更新，结果可能与之前不同。"
    if result.result_code:
        text += f"本回合可通过 result.{result.result_code} 复用该逻辑查询。"
    else:
        text += "本次无可复用编号。"
    return text


def _read_and_render(result: QueryResult, *, max_rows: int = 200) -> dict[str, Any]:
    assert 0 <= result.row_count == len(result.rows) <= max_rows <= 200
    recorded = ReturnedResult(result)
    adapter = SqlQuery(cast(QueryService, recorded))
    args: dict[str, Any] = {"sql": _SQL, "purpose": _PURPOSE, "max_rows": max_rows}
    output = asyncio.run(adapter(_CALLER, args))
    assert len(recorded.calls) == 1
    agent, sql, limits, visibility = recorded.calls[0]
    assert sql == _SQL and limits == QueryLimits(max_rows=max_rows, timeout_seconds=10)
    assert visibility is None
    assert (
        agent.tenant_id,
        agent.user_id,
        agent.installation_id,
        agent.client_id,
        agent.turn_id,
        agent.request_id,
        agent.tool,
        agent.scope,
        agent.exp,
        agent.zens_request_id,
        agent.agent_key,
        agent.agent_version,
        agent.trial,
    ) == (
        _CALLER.tenant,
        _CALLER.user,
        _CALLER.installation,
        _CALLER.client_id,
        _CALLER.turn,
        _CALLER.request,
        "sql_query",
        _CALLER.scope,
        _CALLER.exp,
        _CALLER.zens_id,
        _CALLER.agent,
        _CALLER.version,
        _CALLER.trial,
    )
    assert recorded.result is result
    assert output.text == _old_reader_body(result)
    assert output.datasets == result.dataset_ids
    assert output.columns == tuple(column["name"] for column in result.columns)
    assert output.rows is result.rows and output.total == result.row_count
    payload = render("sql_query", output)
    text, _ = _view(payload)
    assert text.endswith(_old_reader_body(result)[:4000])
    return payload


def _view(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    assert set(payload) == {"content", "isError", "structuredContent"}
    assert payload["isError"] is False
    content = payload["content"]
    assert isinstance(content, list) and len(content) == 1
    assert isinstance(content[0], dict) and set(content[0]) == {"type", "text"}
    assert content[0]["type"] == "text" and isinstance(content[0]["text"], str)
    table = payload["structuredContent"]
    assert isinstance(table, dict) and set(table) in (
        {"columns", "rows"},
        {"columns", "rows", "total"},
    )
    assert isinstance(table["columns"], list) and isinstance(table["rows"], list)
    return content[0]["text"], table


def _bounded(payload: dict[str, Any]) -> tuple[str, dict[str, Any], int, int]:
    text, table = _view(payload)
    assert 1 <= len(table["columns"]) <= 50
    assert all(isinstance(column, str) for column in table["columns"])
    assert len(table["rows"]) <= 200
    assert all(isinstance(row, list) and len(row) == len(table["columns"]) for row in table["rows"])
    projected_bytes = _size({"text": text, "table": table})
    payload_bytes = _size(payload)
    assert projected_bytes <= 30_000
    assert payload_bytes <= 32_768
    return text, table, projected_bytes, payload_bytes


def _first_line(
    text: str,
    shown: int,
    *,
    truncated: bool,
    result_code: str | None = "r1",
    row_bound: int | None = None,
) -> None:
    expected = "【df__sql_query 结果】"
    if result_code:
        expected += f"结果编号 {result_code} · "
    if truncated:
        if row_bound is not None:
            expected += f"超过 {row_bound} 行 · "
        expected += f"表格给出前 {shown} 行(已截断)"
    else:
        expected += f"共 {shown} 行 · 表格给出 {shown} 行"
    assert text.splitlines()[0] == expected


def _wide_rows(count: int) -> tuple[tuple[object, ...], ...]:
    return tuple((n, *("C64样本值" * 8 for _ in range(7))) for n in range(1, count + 1))


def test_projected_200_wide_rows_keep_actual_prefix_and_both_budgets() -> None:
    source = _wide_rows(5000)
    projected = source[:200]
    result = _result(_WIDE_COLUMNS, projected, truncated=True, reason="rows")
    assert len(source) == 5000 and result.row_count == 200
    assert _size({"columns": result.columns, "rows": result.rows}) <= 256 * 1024
    payload = _read_and_render(result)
    text, table, projected_bytes, payload_bytes = _bounded(payload)
    shown = len(table["rows"])
    assert 0 < shown < 200
    assert table["columns"] == list(_WIDE_COLUMNS)
    assert table["rows"] == [list(row) for row in projected[:shown]]
    assert "total" not in table
    _first_line(text, shown, truncated=True, row_bound=200)
    assert "结果已截断" in text and "不是完整结果总数" in text
    assert "result.r1" in text and "来源数据在此期间已更新" not in text
    assert str(projected[0][1]) not in text
    # The next candidate uses only the already-returned prefix and the next returned row.
    # Keep its own current row count in the heading; never invoke the adapter or renderer again.
    next_text = text.replace(
        f"表格给出前 {shown} 行(已截断)", f"表格给出前 {shown + 1} 行(已截断)", 1
    )
    next_table = {**table, "rows": [*table["rows"], list(projected[shown])]}
    next_payload = {
        **payload,
        "content": [{"type": "text", "text": next_text}],
        "structuredContent": next_table,
    }
    assert _size({"text": next_text, "table": next_table}) > 30_000 or _size(next_payload) > 32_768
    print(
        "C64_SQL_RENDER "
        + json.dumps(
            {
                "case": "wide_projection",
                "source_rows": len(source),
                "returned_rows": result.row_count,
                "display_rows": shown,
                "display_columns": len(table["columns"]),
                "projected_bytes": projected_bytes,
                "payload_bytes": payload_bytes,
                "has_total": int("total" in table),
                "upstream_truncated": int(result.truncated),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )


def test_row_limited_gateway_result_reports_its_actual_100_bound() -> None:
    rows: tuple[tuple[object, ...], ...] = tuple((n,) for n in range(1, 101))
    payload = _read_and_render(_result(("seq",), rows, truncated=True, reason="rows"), max_rows=100)
    text, table, _, _ = _bounded(payload)
    assert table == {"columns": ["seq"], "rows": [list(row) for row in rows]}
    _first_line(text, 100, truncated=True, row_bound=100)
    assert "超过 200 行" not in text and "结果已截断" in text


@pytest.mark.parametrize("reason", ["bytes", None], ids=["bytes", "unknown"])
def test_non_row_truncation_never_invents_a_total_or_row_bound(reason: str | None) -> None:
    # None is deliberately a defensive missing-reason DTO, not a claim that a
    # current worker normally emits a contradictory truncation description.
    rows: tuple[tuple[object, ...], ...] = ((1,), (2,), (3,))
    result = _result(("seq",), rows, truncated=True, reason=reason, result_code=None)
    text, table, _, _ = _bounded(_read_and_render(result))
    assert table == {"columns": ["seq"], "rows": [[1], [2], [3]]}
    _first_line(text, 3, truncated=True, result_code=None)
    assert "超过" not in text and "结果已截断" in text
    assert "不是完整结果总数" in text and "本次无可复用编号。" in text


@pytest.mark.parametrize("row_count", [0, 3, 200], ids=["empty", "small", "exactly_200"])
def test_complete_result_has_exact_total_and_actual_first_line(row_count: int) -> None:
    rows: tuple[tuple[object, ...], ...] = tuple((n,) for n in range(1, row_count + 1))
    result = _result(("seq",), rows)
    text, table, _, _ = _bounded(_read_and_render(result))
    assert table == {
        "columns": ["seq"],
        "rows": [list(row) for row in rows],
        "total": row_count,
    }
    _first_line(text, row_count, truncated=False)
    assert "已截断" not in text and "超过" not in text
    assert "result.r1" in text


def test_locally_byte_cropped_complete_result_does_not_publish_a_total() -> None:
    rows = _wide_rows(200)
    result = _result(_WIDE_COLUMNS, rows)
    text, table, _, _ = _bounded(_read_and_render(result))
    shown = len(table["rows"])
    assert 0 < shown < result.row_count
    assert table["columns"] == list(_WIDE_COLUMNS)
    assert table["rows"] == [list(row) for row in rows[:shown]]
    assert "total" not in table
    _first_line(text, shown, truncated=True)
    assert "超过" not in text and "结果已截断" in text
    assert str(rows[0][1]) not in text


@pytest.mark.parametrize("column_count", [50, 51], ids=["fifty", "fifty_one"])
def test_column_limit_preserves_order_and_marks_only_real_omission(column_count: int) -> None:
    columns = tuple(f"field_{n:02d}" for n in range(column_count))
    rows: tuple[tuple[object, ...], ...] = (
        tuple(f"first-{n:02d}" for n in range(column_count)),
        tuple(f"second-{n:02d}" for n in range(column_count)),
    )
    result = _result(columns, rows)
    text, table, _, _ = _bounded(_read_and_render(result))
    assert table["columns"] == list(columns[:50])
    assert table["rows"] == [list(row[:50]) for row in rows]
    if column_count == 50:
        assert table["total"] == 2
        _first_line(text, 2, truncated=False)
        assert "另有" not in text and "已截断" not in text
    else:
        assert "total" not in table
        _first_line(text, 2, truncated=True)
        assert "另有 1 列未在表格中给出。" in text and "结果已截断" in text
    assert "超过" not in text


def test_headers_and_one_row_force_first_thirty_column_fallback() -> None:
    columns = tuple(f"c{n:02d}_" + "栏" * 65 for n in range(50))
    rows: tuple[tuple[object, ...], ...] = (tuple("值" * 200 for _ in columns),)
    assert all(len(name) <= 200 for name in columns)
    result = _result(columns, rows)
    text, table, _, _ = _bounded(_read_and_render(result))
    assert table["columns"] == list(columns[:30])
    assert table["rows"] == [list(rows[0][:30])]
    assert "total" not in table
    _first_line(text, 1, truncated=True)
    assert "另有 20 列未在表格中给出。" in text
    assert "结果已截断" in text and "超过" not in text
    assert str(rows[0][0]) not in text


def test_zero_display_rows_still_report_zero_and_preserve_the_original_body() -> None:
    columns = tuple(f"c{n:02d}_" + "栏" * 196 for n in range(30))
    rows: tuple[tuple[object, ...], ...] = (tuple("值" * 200 for _ in columns),)
    assert all(len(name) == 200 for name in columns)
    result = _result(columns, rows)
    text, table, _, _ = _bounded(_read_and_render(result))
    assert table == {"columns": list(columns), "rows": []}
    _first_line(text, 0, truncated=True)
    assert "结果已截断" in text and "超过" not in text and "另有" not in text
    assert _old_reader_body(result) in text and str(rows[0][0]) not in text


def test_non_sql_complete_table_keeps_the_original_public_shape() -> None:
    body = "接口：固定样例。结果已按当前数据权限过滤。"
    output = Output(body, (), ("label",), (("sample",),), 1)
    payload = render("api_fetch", output)
    assert payload == {
        "content": [{"type": "text", "text": body}],
        "isError": False,
        "structuredContent": {"columns": ["label"], "rows": [["sample"]], "total": 1},
    }
    _bounded(payload)


def _read_summary_payload(applied: dict[str, Any], expected_summary: str) -> str:
    """Consume only the supplied ordinary DTO, without checking or executing a policy."""
    result = replace(_result(("seq",), ((1,),)), applied=applied)
    recorded = ReturnedResult(result)
    adapter = SqlQuery(cast(QueryService, recorded))
    output = asyncio.run(adapter(_CALLER, {"sql": _SQL, "purpose": _PURPOSE, "max_rows": 200}))
    assert len(recorded.calls) == 1
    agent, sql, limits, visibility = recorded.calls[0]
    assert sql == _SQL and limits == QueryLimits(max_rows=200, timeout_seconds=10)
    assert visibility is None
    assert (
        agent.tenant_id,
        agent.user_id,
        agent.installation_id,
        agent.client_id,
        agent.turn_id,
        agent.request_id,
        agent.tool,
        agent.scope,
        agent.exp,
        agent.zens_request_id,
        agent.agent_key,
        agent.agent_version,
        agent.trial,
    ) == (
        _CALLER.tenant,
        _CALLER.user,
        _CALLER.installation,
        _CALLER.client_id,
        _CALLER.turn,
        _CALLER.request,
        "sql_query",
        _CALLER.scope,
        _CALLER.exp,
        _CALLER.zens_id,
        _CALLER.agent,
        _CALLER.version,
        _CALLER.trial,
    )
    body = f"查询目的：{_PURPOSE}。\n{expected_summary}\n本回合可通过 result.r1 复用该逻辑查询。"
    assert output == Output(
        body,
        result.dataset_ids,
        ("seq",),
        result.rows,
        result.row_count,
        result_code="r1",
    )
    assert recorded.result is result
    payload = render("sql_query", output)
    text, table, _, _ = _bounded(payload)
    assert table == {"columns": ["seq"], "rows": [[1]], "total": 1}
    _first_line(text, 1, truncated=False)
    assert text.splitlines()[1:] == body.splitlines()
    assert output.text.splitlines()[1] == expected_summary
    assert text.count(expected_summary) == 1
    assert "结果已按当前数据权限过滤。" not in text
    assert "已截断" not in text and "超过" not in text
    return text


def test_fixed_returned_filtered_summary_is_used_verbatim_on_its_own_line() -> None:
    # This is a fixed already-returned metadata projection, not a policy evaluation.
    applied: dict[str, Any] = {
        "filtered": True,
        "summary": "已按权限过滤数据",
        "datasets": [{"name": "raw.c64_sample", "row_filtered": True, "masked_columns": []}],
    }
    text = _read_summary_payload(applied, "已按权限过滤数据")
    assert text.splitlines()[2] == applied["summary"]
    assert "已按权限过滤数据。" not in text
    assert "权限说明未返回。" not in text
    assert "涉及的数据没有行过滤或脱敏" not in text


def test_missing_or_malformed_returned_summary_is_neutral_and_not_echoed() -> None:
    # These defensive scalar shapes are not claimed to be normal gateway emissions.
    for key in ("filtered", "summary"):
        applied = _result(("seq",), ((1,),)).applied
        del applied[key]
        text = _read_summary_payload(applied, "权限说明未返回。")
        assert "已按权限过滤数据" not in text
        assert "涉及的数据没有行过滤或脱敏" not in text
    for key, value in (("filtered", 1), ("summary", None)):
        applied = _result(("seq",), ((1,),)).applied
        applied[key] = value
        text = _read_summary_payload(applied, "权限说明未返回。")
        assert "已按权限过滤数据" not in text
        assert "涉及的数据没有行过滤或脱敏" not in text
        assert "None" not in text


def test_inconsistent_or_unknown_returned_summary_is_neutral_and_not_echoed() -> None:
    # Unknown content is an inert ordinary fixture, never a hidden predicate or name.
    for filtered, summary in (
        (True, ""),
        (False, "已按权限过滤数据"),
        (True, "普通摘要样例"),
    ):
        applied = _result(("seq",), ((1,),)).applied
        applied["filtered"], applied["summary"] = filtered, summary
        text = _read_summary_payload(applied, "权限说明未返回。")
        assert "已按权限过滤数据" not in text
        assert "涉及的数据没有行过滤或脱敏" not in text
        assert "普通摘要样例" not in text
