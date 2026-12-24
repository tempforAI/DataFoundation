"""Validation for the fixed 06 §5.2 schema and safe template rendering.

Implements only the keywords in the checked-in product schema, not generic
tenant-supplied JSON Schema or remote references.
"""

from __future__ import annotations

import math
import re
from typing import Any
from urllib.parse import quote, unquote

from .schema_v1 import SCHEMA
from .transport import HttpFailure, checked_url

_TEMPLATE = re.compile(r"\{\{(params\.([a-z][a-z0-9_]{0,62})|incremental\.value)\}\}")
_PATH = re.compile(r"\$((?:\.[A-Za-z_][A-Za-z0-9_]*|\['[^'\]]+'\]|\[[0-9]+\])*)\Z")
_TOKEN = re.compile(r"\.([A-Za-z_][A-Za-z0-9_]*)|\['([^'\]]+)'\]|\[([0-9]+)\]")
_FORBIDDEN = {
    "authorization",
    "cookie",
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "upgrade",
    "te",
    "trailer",
}
_MISSING = object()


class SpecFailure(ValueError):
    def __init__(self, pointer: str, code: str = "http_spec_invalid") -> None:
        self.pointer = pointer
        self.code = code
        super().__init__(code)


def _ptr(origin: str, key: str | int) -> str:
    return f"{origin}/{str(key).replace('~', '~0').replace('/', '~1')}"


def _type(value: Any, kind: str) -> bool:
    return {
        "object": type(value) is dict,
        "array": type(value) is list,
        "string": type(value) is str,
        "integer": type(value) is int,
        "number": type(value) in (int, float)
        and (not isinstance(value, float) or math.isfinite(value)),
        "boolean": type(value) is bool,
        "null": value is None,
    }.get(kind, False)


def _equal(x: Any, y: Any) -> bool:
    return type(x) is type(y) and x == y


def _validate(value: Any, schema: dict[str, Any], path: str = "", depth: int = 0) -> None:
    if depth > 40:
        raise SpecFailure(path)
    if "$ref" in schema:
        ref = schema["$ref"]
        _validate(value, SCHEMA["$defs"][ref.removeprefix("#/$defs/")], path, depth + 1)
        return
    if "oneOf" in schema:
        errors = []
        matches = 0
        for option in schema["oneOf"]:
            try:
                _validate(value, option, path, depth + 1)
                matches += 1
            except SpecFailure as exc:
                errors.append(exc)
        if matches != 1:
            raise max(errors, key=lambda x: x.pointer.count("/"), default=SpecFailure(path))
        return
    kind = schema.get("type")
    if kind and not any(_type(value, t) for t in ([kind] if isinstance(kind, str) else kind)):
        raise SpecFailure(path)
    if "const" in schema and not _equal(value, schema["const"]):
        raise SpecFailure(path)
    if "enum" in schema and not any(_equal(value, v) for v in schema["enum"]):
        raise SpecFailure(path)
    if isinstance(value, dict):
        if len(value) > schema.get("maxProperties", 10000):
            raise SpecFailure(path)
        for required in schema.get("required", []):
            if required not in value:
                raise SpecFailure(_ptr(path, required))
        props = schema.get("properties", {})
        additional = schema.get("additionalProperties", True)
        for k, v in value.items():
            if not isinstance(k, str):
                raise SpecFailure(path)
            if k in props:
                _validate(v, props[k], _ptr(path, k), depth + 1)
            elif additional is False:
                raise SpecFailure(_ptr(path, k))
            elif isinstance(additional, dict):
                _validate(v, additional, _ptr(path, k), depth + 1)
    elif isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", 10000):
            raise SpecFailure(path)
        if schema.get("uniqueItems") and any(
            any(_equal(v, prior) for prior in value[:i]) for i, v in enumerate(value)
        ):
            raise SpecFailure(path)
        for i, v in enumerate(value):
            _validate(v, schema.get("items", {}), _ptr(path, i), depth + 1)
    elif isinstance(value, str):
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", 1000000):
            raise SpecFailure(path)
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            raise SpecFailure(path)
    elif type(value) in (int, float):
        if value < schema.get("minimum", -math.inf) or value > schema.get("maximum", math.inf):
            raise SpecFailure(path)
        if value <= schema.get("exclusiveMinimum", -math.inf):
            raise SpecFailure(path)


def _scan(value: Any, path: str, params: set[str] | None, depth: int = 0) -> None:
    if depth > 32:
        raise SpecFailure(path)
    if isinstance(value, dict):
        for k, v in value.items():
            _scan(v, _ptr(path, k), params, depth + 1)
    elif isinstance(value, list):
        for i, v in enumerate(value):
            _scan(v, _ptr(path, i), params, depth + 1)
    elif isinstance(value, str):
        for match in _TEMPLATE.finditer(value):
            if params is not None and match.group(2) and match.group(2) not in params:
                raise SpecFailure(path)
        remainder = _TEMPLATE.sub("", value)
        if "{{" in remainder or "}}" in remainder:
            raise SpecFailure(path)


def _path(value: str, pointer: str) -> None:
    decoded = unquote(value)
    if (
        not value.startswith("/")
        or value.startswith("//")
        or "://" in decoded
        or "\\" in decoded
        or "#" in decoded
        or "?" in decoded
        or any(p in (".", "..") for p in decoded.split("/"))
        or any(ord(c) < 32 for c in decoded)
    ):
        raise SpecFailure(pointer)


def _header_map(headers: dict[str, Any], pointer: str) -> None:
    for name in headers:
        if name.lower() in _FORBIDDEN or name.lower().startswith("proxy-"):
            raise SpecFailure(_ptr(pointer, name))
        if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
            raise SpecFailure(_ptr(pointer, name))


def validate_spec(value: dict[str, Any]) -> None:
    _validate(value, SCHEMA)
    try:
        base = checked_url(value["base_url"])
        if base.query or "{{" in value["base_url"]:
            raise HttpFailure("protocol_error")
    except HttpFailure:
        raise SpecFailure("/base_url") from None
    if value["auth"]["type"] == "oauth2_client_credentials":
        try:
            checked_url(value["auth"]["token_url"])
        except HttpFailure:
            raise SpecFailure("/auth/token_url") from None
    _header_map(value.get("default_headers", {}), "/default_headers")
    # The source-level defaults cannot refer to endpoint-specific parameters.
    for key in ("default_headers", "default_query"):
        _scan(value.get(key, {}), "/" + key, set())
    auth = value["auth"]
    if "{{" in str(auth):
        raise SpecFailure("/auth")
    if auth["type"] == "api_key" and auth["in"] == "header":
        _header_map({auth["name"]: ""}, "/auth/name")
    keys: set[str] = set()
    for group in ("read_endpoints", "write_endpoints"):
        for i, endpoint in enumerate(value.get(group, [])):
            pointer = f"/{group}/{i}"
            if endpoint["key"] in keys:
                raise SpecFailure(pointer + "/key")
            keys.add(endpoint["key"])
            _path(endpoint["path"], pointer + "/path")
            _header_map(endpoint.get("headers", {}), pointer + "/headers")
            params = (
                set(endpoint.get("params", {}).get("properties", {}))
                if group == "read_endpoints"
                else None
            )
            for name in ("path", "query", "headers", "body", "existence_check"):
                _scan(endpoint.get(name), pointer + "/" + name, params)
            if "existence_check" in endpoint:
                _path(endpoint["existence_check"]["path"], pointer + "/existence_check/path")
            if endpoint.get("idempotency_header"):
                _header_map({endpoint["idempotency_header"]: ""}, pointer + "/idempotency_header")
    if value.get("test_endpoint") and value["test_endpoint"] not in {
        x["key"] for x in value.get("read_endpoints", [])
    }:
        raise SpecFailure("/test_endpoint")


def json_path(value: Any, path: str = "$") -> Any:
    if not _PATH.fullmatch(path):
        raise HttpFailure("protocol_error")
    for match in _TOKEN.finditer(path):
        key: str | int = int(match[3]) if match[3] is not None else (match[1] or match[2])
        if isinstance(key, int) and isinstance(value, list) and key < len(value):
            value = value[key]
        elif isinstance(key, str) and isinstance(value, dict):
            value = value.get(key)
        else:
            return None
    return value


def render(
    value: Any, params: dict[str, Any], *, mode: str = "body", incremental: Any = None
) -> Any:
    if isinstance(value, dict):
        return {
            k: result
            for k, v in value.items()
            if (result := render(v, params, mode=mode, incremental=incremental)) is not _MISSING
        }
    if isinstance(value, list):
        result = [render(v, params, mode=mode, incremental=incremental) for v in value]
        if any(v is _MISSING for v in result):
            raise SpecFailure("", "api_params_invalid")
        return result
    if not isinstance(value, str):
        return value

    def resolve(match: re.Match[str]) -> Any:
        return params.get(match[2]) if match[2] else incremental

    single = _TEMPLATE.fullmatch(value)
    if single:
        replacement = resolve(single)
        if replacement is None:
            if mode == "path":
                raise SpecFailure("", "api_params_invalid")
            return _MISSING
        if mode == "body":
            return replacement

    def substitute(match: re.Match[str]) -> str:
        replacement = resolve(match)
        if replacement is None or not isinstance(replacement, (str, int, float, bool)):
            raise SpecFailure("", "api_params_invalid")
        text = str(replacement)
        if mode == "path":
            # Encode an entire parameter as a segment; reject traversal even
            # when input was percent-encoded or a standalone dot segment.
            if text in (".", "..") or any(c in text for c in ("\\", "/")):
                raise SpecFailure("", "api_params_invalid")
            text = quote(text, safe="")
        return text

    return _TEMPLATE.sub(substitute, value)
