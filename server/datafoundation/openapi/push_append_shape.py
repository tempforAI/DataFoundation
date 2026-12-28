"""Reserved append-only push batch shape validation.

Only a trusted current, fixed primitive/decimal schema. No app auth, authorization,
idempotency reservation, quota, file, network, SQL, job, upload or commit.
Unsupported upsert/version/late-time policies and other types remain off.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Literal

_KEY = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_DECIMAL_TYPE = re.compile(r"decimal\(([1-9][0-9]?),([0-9]|[1-9][0-9])\)\Z")
_FIXED = re.compile(r"-?[0-9]+(?:\.[0-9]+)?\Z")
_INTEGER = re.compile(r"-?(?:0|[1-9][0-9]*)\Z")
# Parameterized decimal(p,s) names are validated by _schema, not a static Literal.
Logical = str
Cell = str | int | bool | date | Decimal | None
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


def _decimal_shape(logical: str) -> tuple[int, int] | None:
    match = _DECIMAL_TYPE.fullmatch(logical)
    if match is None:
        return None
    precision, scale = int(match[1]), int(match[2])
    return (precision, scale) if 1 <= precision <= 38 and 0 <= scale <= precision else None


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
            or (
                col.type not in {"string", "integer", "boolean", "date"}
                and _decimal_shape(col.type) is None
            )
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


@dataclass(frozen=True)
class _NumberText:
    spelling: str = field(repr=False)


def _decode_exact(raw: bytes) -> object:
    value: object = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_object,
        parse_constant=_constant,
        parse_int=_NumberText,
        parse_float=_NumberText,
    )
    return value


def _compact_size(value: object) -> int:
    if type(value) is _NumberText:
        # JSON defines number tokens as ASCII; keep their original precision and spelling.
        return len(value.spelling)
    if type(value) is list:
        return 2 + max(0, len(value) - 1) + sum(_compact_size(item) for item in value)
    if type(value) is dict:
        return (
            2
            + max(0, len(value) - 1)
            + sum(_compact_size(key) + 1 + _compact_size(item) for key, item in value.items())
        )
    return len(
        json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
            "utf-8"
        )
    )


def _decimal_cell(value: object, precision: int, scale: int) -> Decimal | None:
    if type(value) is _NumberText:
        spelling = value.spelling
    elif type(value) is str and _FIXED.fullmatch(value):
        spelling = value
    else:
        return None
    try:
        number = Decimal(spelling)
    except (InvalidOperation, ValueError):
        return None
    parts = number.as_tuple()
    exponent = parts.exponent
    if not isinstance(exponent, int):
        return None
    digits = parts.digits
    if not any(digits):
        return Decimal((parts.sign, (0,), -scale))
    end = len(digits)
    while digits[end - 1] == 0:
        end -= 1
        exponent += 1
    padding = exponent + scale
    if padding < 0 or end + padding > precision:
        return None
    # Exact tuple construction: never round under the ambient Decimal context.
    return Decimal((parts.sign, digits[:end] + (0,) * padding, -scale))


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
    if col.type == "integer":
        if (
            type(value) is _NumberText
            and len(value.spelling) <= 20
            and _INTEGER.fullmatch(value.spelling)
        ):
            value = int(value.spelling)
        if type(value) is int and -(2**63) <= value < 2**63:
            return value, None
    if col.type == "boolean" and type(value) is bool:
        return value, None
    if col.type == "date" and type(value) is str and _DATE.fullmatch(value):
        try:
            return date.fromisoformat(value), None
        except ValueError:
            pass
    shape = _decimal_shape(col.type)
    if shape is not None:
        exact = _decimal_cell(value, *shape)
        if exact is not None:
            return exact, None
    return None, "type_mismatch"


def check_append(schema: AppendSchema, raw: bytes) -> CheckedAppend:
    _schema(schema)
    if type(raw) is not bytes or not raw:
        raise PushShapeInvalid("bad_request")
    if len(raw) > 4 * 1024 * 1024:
        raise PushShapeInvalid("push_batch_too_large")
    exact_numbers = any(_decimal_shape(col.type) is not None for col in schema.columns)
    try:
        if exact_numbers:
            body = _decode_exact(raw)
        else:
            body = json.loads(
                raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_constant
            )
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
            if exact_numbers:
                row_bytes = _compact_size(row)
            else:
                row_bytes = len(
                    json.dumps(
                        row, ensure_ascii=False, allow_nan=False, separators=(",", ":")
                    ).encode("utf-8")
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
