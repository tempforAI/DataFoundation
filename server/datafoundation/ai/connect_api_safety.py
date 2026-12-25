"""Shared identifier credential check for API extraction and trial metadata."""

from __future__ import annotations

import re

_ENTROPY = re.compile(r"(?<![a-zA-Z0-9])[A-Za-z0-9_+/=-]{20,}(?![a-zA-Z0-9])")


def suspected_identifier(value: str) -> bool:
    return any(
        any(c.isalpha() for c in m[0]) and any(c.isdigit() for c in m[0])
        for m in _ENTROPY.finditer(value)
    )


def remove_suspected_identifiers(value: str) -> str:
    return _ENTROPY.sub(
        lambda m: "" if any(c.isalpha() for c in m[0]) and any(c.isdigit() for c in m[0]) else m[0],
        value,
    )


def contains_long_identifier(value: str) -> bool:
    return _ENTROPY.search(value) is not None
