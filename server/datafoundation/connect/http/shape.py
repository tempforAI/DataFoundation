"""Bounded deterministic HTTP result projection, no authorization decisions.

Output is intended only as internal temporary data for the policy gateway.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

from .spec import json_path

MAX_COLUMNS = 500


@dataclass(frozen=True)
class Column:
    name: str
    label: str
    kind: str


@dataclass(frozen=True)
class Projected:
    columns: tuple[Column, ...]
    rows: tuple[dict[str, Any], ...]
    cast_failures: dict[str, int]
    columns_truncated: bool


def normalize(label: str) -> str:
    if not label.isascii():
        return "f_" + hashlib.sha1(label.encode(), usedforsecurity=False).hexdigest()[:8]
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", label)
    value = re.sub(r"[^a-z0-9_]", "_", value.lower()).strip("_") or "f_empty"
    if not value[0].isalpha():
        value = "f_" + value
    return value[:58]


def _leaves(
    value: dict[str, Any], prefix: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], Any]]:
    for key, item in value.items():
        path = (*prefix, key)
        if isinstance(item, dict) and len(path) < 3:
            yield from _leaves(item, path)
        else:
            yield path, item


def _kind(value: Any) -> str:
    if type(value) is bool:
        return "boolean"
    if type(value) is int:
        return "integer" if -(2**63) <= value < 2**63 else "string"
    if isinstance(value, float):
        return "float"
    if isinstance(value, (dict, list)):
        return "json"
    return "string"


def _merge(previous: str | None, new: str) -> str:
    if previous is None or previous == new:
        return new
    if {previous, new} == {"integer", "float"}:
        return "float"
    return "string"


def _cast(value: Any, kind: str, scale: int = 10, format: str | None = None) -> Any:
    if value is None:
        return None
    if kind == "json":
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if kind == "string":
        return (
            json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            if isinstance(value, (list, dict))
            else str(value)
        )
    if kind == "integer":
        if type(value) is bool or not re.fullmatch(r"-?\d+", str(value), re.ASCII):
            raise ValueError
        result = int(value)
        if not -(2**63) <= result < 2**63:
            raise ValueError
        return result
    if kind == "decimal":
        if type(value) is bool:
            raise ValueError
        number = Decimal(str(value))
        if not number.is_finite() or number.adjusted() >= 38 - scale:
            raise ValueError
        with localcontext() as context:
            context.prec = 38
            return number.quantize(Decimal(1).scaleb(-scale))
    if kind == "float":
        if type(value) is bool:
            raise ValueError
        f = float(value)
        if not math.isfinite(f):
            raise ValueError
        return f
    if kind == "boolean":
        if type(value) is bool:
            return value
        if isinstance(value, str) and value.lower() in ("true", "false"):
            return value.lower() == "true"
        raise ValueError
    if kind == "date":
        return (
            datetime.strptime(str(value), format).date()
            if format
            else date.fromisoformat(str(value))
        )
    if kind in ("timestamp", "timestamptz"):
        timestamp = (
            datetime.strptime(str(value), format) if format else datetime.fromisoformat(str(value))
        )
        if (timestamp.tzinfo is None) != (kind == "timestamp"):
            raise ValueError
        return timestamp
    raise ValueError


def project(
    records: tuple[dict[str, Any], ...], fields: list[dict[str, Any]] | None = None
) -> Projected:
    failures: dict[str, int] = {}
    result = []
    truncated = False
    if fields is not None:
        columns = tuple(Column(f["name"], f.get("label", f["name"]), f["type"]) for f in fields)
        for record in records:
            row = {}
            for f in fields:
                value = json_path(record, f["path"])
                try:
                    row[f["name"]] = _cast(value, f["type"], f.get("scale", 10), f.get("format"))
                except (ValueError, TypeError, InvalidOperation, OverflowError):
                    row[f["name"]] = None
                    failures[f["name"]] = failures.get(f["name"], 0) + 1
            result.append(row)
        return Projected(columns, tuple(result), failures, False)
    names: dict[tuple[str, ...], str] = {}
    kinds: dict[tuple[str, ...], str] = {}
    used: set[str] = set()
    for record in records:
        for path, value in _leaves(record):
            if path not in names:
                if len(names) >= MAX_COLUMNS:
                    truncated = True
                    continue
                label = "__".join(path)
                candidate = normalize(label)
                name = candidate
                suffix = 2
                while name in used:
                    name = f"{candidate}_{suffix}"
                    suffix += 1
                names[path] = name
                used.add(name)
            if value is not None:
                kinds[path] = _merge(kinds.get(path), _kind(value))
    columns = tuple(
        Column(name, "__".join(path), kinds.get(path, "string")) for path, name in names.items()
    )
    for record in records:
        row = {name: None for name in names.values()}
        for path, value in _leaves(record):
            if path not in names:
                continue
            name = names[path]
            try:
                row[name] = _cast(value, kinds.get(path, "string"))
            except (ValueError, TypeError, InvalidOperation, OverflowError):
                failures[name] = failures.get(name, 0) + 1
                row[name] = None
        result.append(row)
    return Projected(columns, tuple(result), failures, truncated)
