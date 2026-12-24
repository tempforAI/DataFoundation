"""Conservative 06 §7.2 parameter schema, canonicalization and safe confirmation."""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date, datetime
from typing import Any, cast
from uuid import UUID

_KEY = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_PATTERN = re.compile(
    r"(?:\^|\$|[A-Za-z0-9_ .-]|\\[dDsSwW]|\[[A-Za-z0-9_ -]+\]"
    r"(?:\{\d{1,4}(?:,\d{1,4})?\}|[?+*])?)+\Z"
)
_TEMPLATE = re.compile(r"\{\{(params\.([a-z][a-z0-9_]{0,63})|affected_rows)\}\}")
_ALLOWED = {
    "type",
    "enum",
    "const",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "pattern",
    "format",
    "default",
    "description",
    "x-df-label",
    "x-df-sensitive",
    "items",
    "maxItems",
    "minItems",
}


class ActionFailure(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def canonical(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _safe_pattern(value: Any) -> bool:
    # Deliberately narrower than arbitrary regular expressions: no groups,
    # alternation, dot repetition, backreferences or nested quantifiers.
    if not isinstance(value, str) or not 1 <= len(value) <= 200 or not _PATTERN.fullmatch(value):
        return False
    # Only finitely bounded class repetitions; avoid polynomial backtracking
    # over adjacent unbounded tokens.
    if any(c in value for c in ("*", "+", "?")):
        return False
    repetitions = re.findall(r"\{(\d+)(?:,(\d+))?\}", value)
    return sum(bool(high) for _, high in repetitions) <= 1 and all(
        0 <= int(low) <= int(high or low) <= 1000 for low, high in repetitions
    )


def _definition(s: Any, max_rows: int, *, array: bool = True) -> None:
    if not isinstance(s, dict) or set(s) - _ALLOWED:
        raise ActionFailure("validation_failed")
    kind = s.get("type")
    if kind not in ("string", "integer", "number", "boolean", "array"):
        raise ActionFailure("validation_failed")
    if "x-df-sensitive" in s and type(s["x-df-sensitive"]) is not bool:
        raise ActionFailure("validation_failed")
    if kind == "array":
        if not array or type(s.get("maxItems")) is not int or not 1 <= s["maxItems"] <= max_rows:
            raise ActionFailure("validation_failed")
        _definition(s.get("items"), max_rows, array=False)
    elif "items" in s or "maxItems" in s or "minItems" in s:
        raise ActionFailure("validation_failed")
    if kind == "string":
        if type(s.get("maxLength")) is not int or not 0 <= s["maxLength"] <= 1000:
            raise ActionFailure("validation_failed")
        if "pattern" in s and not _safe_pattern(s["pattern"]):
            raise ActionFailure("validation_failed")
        if s.get("format") not in (None, "date", "date-time", "email"):
            raise ActionFailure("validation_failed")
    elif set(s) & {"maxLength", "minLength", "pattern", "format"}:
        raise ActionFailure("validation_failed")
    if "enum" in s and (not isinstance(s["enum"], list) or not 1 <= len(s["enum"]) <= 100):
        raise ActionFailure("validation_failed")
    for bound in ("minimum", "maximum", "minLength", "minItems"):
        if bound in s and (type(s[bound]) not in (int, float) or not math.isfinite(s[bound])):
            raise ActionFailure("validation_failed")


def schema_validate(schema: dict[str, Any], max_rows: int = 1000) -> None:
    if (
        set(schema) - {"type", "additionalProperties", "properties", "required", "description"}
        or schema.get("type") != "object"
        or schema.get("additionalProperties") is not False
    ):
        raise ActionFailure("validation_failed")
    props = schema.get("properties", {})
    required = schema.get("required", [])
    if (
        not isinstance(props, dict)
        or len(props) > 30
        or not isinstance(required, list)
        or any(not isinstance(x, str) or x not in props for x in required)
    ):
        raise ActionFailure("validation_failed")
    for key, s in props.items():
        if not isinstance(key, str) or not _KEY.fullmatch(key):
            raise ActionFailure("validation_failed")
        _definition(s, max_rows)
        if "default" in s:
            try:
                _value(s["default"], s)
            except ActionFailure:
                raise ActionFailure("validation_failed") from None


def _value(value: Any, s: dict[str, Any]) -> None:
    kind = s["type"]
    valid = (
        kind == "string"
        and isinstance(value, str)
        or kind == "integer"
        and type(value) is int
        or kind == "number"
        and type(value) in (int, float)
        and math.isfinite(value)
        or kind == "boolean"
        and type(value) is bool
        or kind == "array"
        and isinstance(value, list)
    )
    if not valid:
        raise ActionFailure("action_params_invalid")
    if "enum" in s and not any(type(value) is type(v) and value == v for v in s["enum"]):
        raise ActionFailure("action_params_invalid")
    if "const" in s and (type(value) is not type(s["const"]) or value != s["const"]):
        raise ActionFailure("action_params_invalid")
    if kind == "string":
        if "\x00" in value or not s.get("minLength", 0) <= len(value) <= s["maxLength"]:
            raise ActionFailure("action_params_invalid")
        if "pattern" in s and re.search(s["pattern"], value) is None:
            raise ActionFailure("action_params_invalid")
        try:
            if s.get("format") == "date":
                date.fromisoformat(value)
            elif s.get("format") == "date-time":
                if datetime.fromisoformat(value).tzinfo is None:
                    raise ValueError
            elif s.get("format") == "email" and not re.fullmatch(
                r"[^\s@]+@[^\s@]+\.[^\s@]+", value
            ):
                raise ValueError
        except ValueError:
            raise ActionFailure("action_params_invalid") from None
    elif kind in ("number", "integer"):
        if value < s.get("minimum", -math.inf) or value > s.get("maximum", math.inf):
            raise ActionFailure("action_params_invalid")
    elif kind == "array":
        if not s.get("minItems", 0) <= len(value) <= s["maxItems"]:
            raise ActionFailure("action_params_invalid")
        for item in value:
            _value(item, s["items"])


def params_validate(
    schema: dict[str, Any], params: dict[str, Any], max_rows: int = 1000
) -> dict[str, Any]:
    schema_validate(schema, max_rows)
    props = schema.get("properties", {})
    if not isinstance(params, dict) or set(params) - set(props):
        raise ActionFailure("action_params_invalid")
    result = {}
    for key, s in props.items():
        if key in params:
            value = params[key]
        elif "default" in s:
            value = s["default"]
        elif key in schema.get("required", []):
            raise ActionFailure("action_params_invalid")
        else:
            continue
        _value(value, s)
        result[key] = value
    return cast(dict[str, Any], json.loads(canonical(result)))


def masked(schema: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    return {
        k: "***"
        if schema["properties"][k].get("x-df-sensitive")
        or schema["properties"][k].get("items", {}).get("x-df-sensitive")
        else v
        for k, v in params.items()
    }


def _render(
    template: str, params: dict[str, Any], affected: int | None, *, limit: int, allow_rows: bool
) -> str:
    if not template or len(template) > limit:
        raise ActionFailure("validation_failed")
    if "{{" in _TEMPLATE.sub("", template) or "}}" in _TEMPLATE.sub("", template):
        raise ActionFailure("validation_failed")

    def replace(match: re.Match[str]) -> str:
        key = match[2]
        if key is None:
            if not allow_rows:
                raise ActionFailure("validation_failed")
            return "未知" if affected is None else str(affected)
        if key not in params:
            raise ActionFailure("action_params_invalid")
        value = params[key]
        text = value if isinstance(value, str) else canonical(value)
        if not allow_rows and any(ord(c) < 32 or ord(c) == 127 for c in text):
            raise ActionFailure("validation_failed")
        clean = "".join(c for c in text if ord(c) >= 32 and ord(c) != 127)
        return clean[:100] if allow_rows else clean

    result = _TEMPLATE.sub(replace, template)
    if len(result) > 500 or "\x00" in result:
        raise ActionFailure("validation_failed")
    return result


def summary(
    template: str, schema: dict[str, Any], params: dict[str, Any], affected: int | None
) -> str:
    return _render(template, masked(schema, params), affected, limit=300, allow_rows=True)


def idem(
    action: UUID, version: int, template: str, schema: dict[str, Any], params: dict[str, Any]
) -> str:
    if not template:
        return hashlib.sha256(f"{action}|{version}|{canonical(params)}".encode()).hexdigest()
    safe = masked(schema, params)
    if any(
        match[2] is not None and safe.get(match[2]) == "***"
        for match in _TEMPLATE.finditer(template)
    ):
        raise ActionFailure("validation_failed")
    result = _render(template, params, None, limit=200, allow_rows=False)
    if not 1 <= len(result) <= 200 or any(ord(c) < 32 or ord(c) == 127 for c in result):
        raise ActionFailure("validation_failed")
    return result
