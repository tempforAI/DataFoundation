"""Trusted per-cursor temporary relations and wire-bounded native result fetching."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from uuid import UUID

import duckdb

from .factory import EngineUnavailable

_VISIBLE_NAME = re.compile(r"^__vis_[0-9]{1,3}$")


@dataclass(frozen=True)
class TemporaryVisible:
    name: str
    keys: tuple[tuple[str, ...], ...] = field(repr=False)


def validate_visible(relations: tuple[TemporaryVisible, ...]) -> None:
    if len(relations) > 32 or len({r.name for r in relations}) != len(relations):
        raise EngineUnavailable("invalid temporary relation plan")
    total = 0
    for relation in relations:
        if not _VISIBLE_NAME.fullmatch(relation.name) or not 1 <= len(relation.keys) <= 20_000:
            raise EngineUnavailable("invalid temporary relation plan")
        width = len(relation.keys[0])
        if not 1 <= width <= 3:
            raise EngineUnavailable("invalid temporary relation shape")
        for row in relation.keys:
            if len(row) != width or any(
                not isinstance(value, str) or "\x00" in value for value in row
            ):
                raise EngineUnavailable("invalid temporary relation shape")
            total += sum(len(value.encode("utf-8")) for value in row)
            if total > 16 * 1024 * 1024:
                raise EngineUnavailable("temporary relation size limit")


def install_visible(
    cursor: duckdb.DuckDBPyConnection,
    relations: tuple[TemporaryVisible, ...],
    created: list[str],
    aborted: Callable[[], bool],
) -> None:
    validate_visible(relations)
    for relation in relations:
        if aborted():
            raise EngineUnavailable("query interrupted")
        # Identifier is validated by an anchored exact ASCII regex before use,
        # and key values are always driver-bound, never interpolated.
        columns = ", ".join(f"k{i + 1} VARCHAR" for i in range(len(relation.keys[0])))
        placeholders = ", ".join("?" for _ in relation.keys[0])
        cursor.execute(f'CREATE TEMP TABLE "{relation.name}" ({columns})')  # noqa: S608
        created.append(relation.name)
        for pos in range(0, len(relation.keys), 512):
            if aborted():
                raise EngineUnavailable("query interrupted")
            cursor.executemany(
                f'INSERT INTO "{relation.name}" VALUES ({placeholders})',  # noqa: S608
                relation.keys[pos : pos + 512],
            )


def cleanup_visible(cursor: duckdb.DuckDBPyConnection, created: list[str]) -> None:
    for name in reversed(created):
        if not _VISIBLE_NAME.fullmatch(name):
            raise EngineUnavailable("invalid temporary relation cleanup")
        cursor.execute(f'DROP TABLE temp.main."{name}"')  # noqa: S608


def encode_cell(value: object) -> object:
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, int):
        return str(value) if abs(value) > 2**53 else value
    if isinstance(value, float):
        return (
            value
            if math.isfinite(value)
            else ("NaN" if math.isnan(value) else "Infinity" if value > 0 else "-Infinity")
        )
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    # Complex/binary values are not part of the query response contract.
    raise EngineUnavailable("unsupported query result type")


def wire_row(row: tuple[object, ...]) -> tuple[tuple[object, ...], int]:
    encoded = tuple(encode_cell(value) for value in row)
    data = json.dumps(encoded, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(
        "utf-8"
    )
    return encoded, len(data)
