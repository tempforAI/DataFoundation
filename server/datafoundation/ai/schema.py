"""Bounded JSON Schema 2020-12 subset for the single emit payload."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from typing import Any

from datafoundation.ai.errors import AiError

_KEYS = frozenset(
    {
        "type",
        "properties",
        "required",
        "enum",
        "items",
        "minItems",
        "maxItems",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "pattern",
        "additionalProperties",
    }
)
_TYPES = {"object", "array", "string", "integer", "number", "boolean", "null"}


def check_schema(value: Mapping[str, Any], depth: int = 0) -> None:
    if depth > 8 or not set(value) <= _KEYS:
        raise AiError("ai_output_invalid")
    typ = value.get("type")
    if typ is not None and typ not in _TYPES:
        raise AiError("ai_output_invalid")
    if typ == "object":
        props = value.get("properties", {})
        required = value.get("required", [])
        if (
            not isinstance(props, dict)
            or len(props) > 200
            or not isinstance(required, list)
            or any(not isinstance(k, str) or k not in props for k in required)
            or value.get("additionalProperties", False) is not False
        ):
            raise AiError("ai_output_invalid")
        for key, child in props.items():
            if not isinstance(key, str) or len(key) > 100 or not isinstance(child, dict):
                raise AiError("ai_output_invalid")
            check_schema(child, depth + 1)
    if typ == "array":
        child = value.get("items")
        if not isinstance(child, dict):
            raise AiError("ai_output_invalid")
        check_schema(child, depth + 1)
    if "pattern" in value:
        if not isinstance(value["pattern"], str) or len(value["pattern"]) > 200:
            raise AiError("ai_output_invalid")
        try:
            re.compile(value["pattern"])
        except re.error:
            raise AiError("ai_output_invalid") from None
    for key in ("minItems", "maxItems", "minLength", "maxLength"):
        if key in value and (type(value[key]) is not int or not 0 <= value[key] <= 100_000):
            raise AiError("ai_output_invalid")
    for key in ("minimum", "maximum"):
        if key in value and (type(value[key]) not in (int, float) or not math.isfinite(value[key])):
            raise AiError("ai_output_invalid")
    if "enum" in value and (not isinstance(value["enum"], list) or len(value["enum"]) > 200):
        raise AiError("ai_output_invalid")


def validate(value: object, schema: Mapping[str, Any]) -> tuple[str, ...]:
    issues: list[str] = []

    def fail(path: str, reason: str) -> None:
        if len(issues) < 5:
            issues.append(f"{path}: {reason}")

    def walk(v: object, rule: Mapping[str, Any], path: str, depth: int) -> None:
        if len(issues) >= 5:
            return
        if depth > 16:
            fail(path, "depth")
            return
        typ = rule.get("type")
        valid = {
            "object": isinstance(v, dict),
            "array": isinstance(v, list),
            "string": isinstance(v, str),
            "integer": type(v) is int,
            "number": type(v) in (int, float),
            "boolean": type(v) is bool,
            "null": v is None,
        }
        if typ is not None and not valid.get(typ, False):
            fail(path, "type")
            return
        if "enum" in rule and v not in rule["enum"]:
            fail(path, "enum")
        if isinstance(v, dict):
            props = rule.get("properties", {})
            for key in rule.get("required", []):
                if key not in v:
                    fail(path + "." + key, "required")
            for key, child in v.items():
                if key not in props:
                    fail(path, "unexpected field")
                else:
                    walk(child, props[key], path + "." + key, depth + 1)
        elif isinstance(v, list):
            if not rule.get("minItems", 0) <= len(v) <= rule.get("maxItems", 100_000):
                fail(path, "array length")
            for i, item in enumerate(v[:100_000]):
                walk(item, rule.get("items", {}), f"{path}[{i}]", depth + 1)
        elif isinstance(v, str):
            if not rule.get("minLength", 0) <= len(v) <= rule.get("maxLength", 100_000):
                fail(path, "string length")
            if "pattern" in rule and not re.search(rule["pattern"], v):
                fail(path, "pattern")
        elif type(v) in (int, float):
            if (
                not isinstance(v, (int, float))
                or not math.isfinite(v)
                or v < rule.get("minimum", -math.inf)
                or v > rule.get("maximum", math.inf)
            ):
                fail(path, "number range")

    walk(value, schema, "$", 0)
    return tuple(issues)


def parse(raw: str) -> object:
    if not isinstance(raw, str) or len(raw) > 256_000:
        raise AiError("ai_output_invalid")
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end < start:
        raise AiError("ai_output_invalid")

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in items:
            if k in out:
                raise ValueError
            out[k] = v
        return out

    def constant(_: str) -> None:
        raise ValueError

    try:
        return json.loads(raw[start : end + 1], object_pairs_hook=pairs, parse_constant=constant)
    except (ValueError, RecursionError):
        raise AiError("ai_output_invalid") from None
