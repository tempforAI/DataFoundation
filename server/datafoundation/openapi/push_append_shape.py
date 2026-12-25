"""Reserved append-only push batch shape validation.

Only a trusted current, fixed primitive schema. No app auth, authorization,
idempotency reservation, quota, file, network, SQL, job, upload or commit.
Unsupported upsert/version/late-time policies and nonprimitive types remain off.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Literal

_KEY = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
Logical = Literal["string", "integer", "boolean", "date"]
Cell = str | int | bool | date | None
ProblemCode = Literal["type_mismatch", "required", "unknown_field", "too_long", "nul_char"]


@dataclass(frozen=True)
class AppendColumn:
    name: str
    type: Logical
    nullable: bool
    max_length: int | None = None


@dataclass(frozen=True)
class AppendSchema:
    columns: tuple[AppendColumn, ...]


@dataclass(frozen=True)
class Problem:
    row: int
    field: str
    code: ProblemCode


class PushShapeInvalid(ValueError):
    def __init__(
        self, code: str, problems: tuple[Problem, ...] = (), *, truncated: bool = False
    ) -> None:
        super().__init__(code)
        self.code = code
        self.problems = problems
        self.truncated = truncated


@dataclass(frozen=True)
class CheckedAppend:
    body_sha256: str = field(repr=False)
    rows: tuple[tuple[Cell, ...], ...] = field(repr=False)
    byte_count: int


def _schema(schema: AppendSchema) -> None:
    if (
        type(schema) is not AppendSchema
        or type(schema.columns) is not tuple
        or not 1 <= len(schema.columns) <= 500
    ):
        raise PushShapeInvalid("push_stream_unavailable")
    names: set[str] = set()
    for col in schema.columns:
        if (
            type(col) is not AppendColumn
            or type(col.name) is not str
            or not _KEY.fullmatch(col.name)
            or col.name.startswith("_df_")
            or col.name in names
            or type(col.type) is not str
            or col.type not in {"string", "integer", "boolean", "date"}
            or type(col.nullable) is not bool
            or (
                col.type == "string"
                and col.max_length is not None
                and (type(col.max_length) is not int or not 1 <= col.max_length <= 65_535)
            )
            or (col.type != "string" and col.max_length is not None)
        ):
            raise PushShapeInvalid("push_stream_unavailable")
        names.add(col.name)


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise PushShapeInvalid("bad_request")
        result[key] = value
    return result


def _constant(_: str) -> object:
    raise PushShapeInvalid("bad_request")


def _cell(value: object, col: AppendColumn) -> tuple[Cell, ProblemCode | None]:
    if value is None:
        return (None, None) if col.nullable else (None, "required")
    if type(value) is str and "\x00" in value:
        return None, "nul_char"
    if col.type == "string" and type(value) is str:
        try:
            value.encode("utf-8")
        except UnicodeError:
            return None, "type_mismatch"
        if len(value) > (col.max_length if col.max_length is not None else 4096):
            return None, "too_long"
        return value, None
    if col.type == "integer" and type(value) is int and -(2**63) <= value < 2**63:
        return value, None
    if col.type == "boolean" and type(value) is bool:
        return value, None
    if col.type == "date" and type(value) is str and _DATE.fullmatch(value):
        try:
            return date.fromisoformat(value), None
        except ValueError:
            pass
    return None, "type_mismatch"


def check_append(schema: AppendSchema, raw: bytes) -> CheckedAppend:
    _schema(schema)
    if type(raw) is not bytes or not raw:
        raise PushShapeInvalid("bad_request")
    if len(raw) > 4 * 1024 * 1024:
        raise PushShapeInvalid("push_batch_too_large")
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_constant)
    except PushShapeInvalid:
        raise
    except (UnicodeError, ValueError, RecursionError):
        raise PushShapeInvalid("bad_request") from None
    if (
        type(body) is not dict
        or not {"rows"} <= body.keys() <= {"op", "rows"}
        or body.get("op", "append") != "append"
        or type(body["rows"]) is not list
    ):
        raise PushShapeInvalid("bad_request")
    rows = body["rows"]
    if not 1 <= len(rows) <= 5000:
        raise PushShapeInvalid("push_batch_too_large")
    names = {col.name for col in schema.columns}
    accepted: list[tuple[Cell, ...]] = []
    problems: list[Problem] = []
    truncated = False

    def record(problem: Problem) -> None:
        nonlocal truncated
        if len(problems) == 100:
            truncated = True
        else:
            problems.append(problem)

    for i, row in enumerate(rows):
        if type(row) is not dict:
            record(Problem(i, "$", "type_mismatch"))
            continue
        if not row.keys() <= names:
            # Unknown field names are not reflected in an error response.
            record(Problem(i, "$", "unknown_field"))
            continue
        try:
            row_bytes = len(
                json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
                    "utf-8"
                )
            )
        except (ValueError, UnicodeError, RecursionError):
            record(Problem(i, "$", "type_mismatch"))
            continue
        if row_bytes > 65_536:
            record(Problem(i, "$", "too_long"))
            continue
        cells: list[Cell] = []
        for col in schema.columns:
            cell, error = _cell(row.get(col.name), col)
            if error is not None:
                record(Problem(i, col.name, error))
            cells.append(cell)
        accepted.append(tuple(cells))
    if problems:
        raise PushShapeInvalid("push_rows_invalid", tuple(problems), truncated=truncated)
    return CheckedAppend(hashlib.sha256(raw).hexdigest(), tuple(accepted), len(raw))
