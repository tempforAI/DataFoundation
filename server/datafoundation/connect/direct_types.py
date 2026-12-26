"""Canonical engine types from bounded PostgreSQL discovery metadata."""

from __future__ import annotations

import re

_TYPES = {
    "string": "VARCHAR",
    "integer": "BIGINT",
    "float": "DOUBLE",
    "boolean": "BOOLEAN",
    "date": "DATE",
    "time": "TIME",
    "timestamp": "TIMESTAMP",
    "timestamptz": "TIMESTAMPTZ",
    "json": "JSON",
    "binary": "BLOB",
    "uuid": "UUID",
}


def engine_type(logical: str, native: str) -> str | None:
    if logical == "integer":
        return {"smallint": "SMALLINT", "integer": "INTEGER", "bigint": "BIGINT"}.get(
            native.lower(), "BIGINT"
        )
    if re.fullmatch(r"decimal\((?:[1-9]|[12][0-9]|3[0-8]),(?:[0-9]|[12][0-9]|3[0-8])\)", logical):
        return logical.upper()
    return _TYPES.get(logical)
