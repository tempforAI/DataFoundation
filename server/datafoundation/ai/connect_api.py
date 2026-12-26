"""Deterministic HTTP API draft extraction and bounded, explicit read-only trial.

Never follows document servers, remote references or credential examples.
Every candidate passes the actual P112 connector schema before being returned.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote

import yaml  # type: ignore[import-untyped]

from datafoundation.connect.http.shape import normalize
from datafoundation.connect.http.spec import SpecFailure, validate_spec
from datafoundation.connect.http.transport import HttpFailure, checked_url

from .connect_api_safety import contains_long_identifier, remove_suspected_identifiers
from .connect_api_safety import suspected_identifier as _suspected
from .connect_api_trial import TrialResult as TrialResult
from .connect_api_trial import trial_read as trial_read
from .connect_api_trial import trial_reads as trial_reads
from .errors import AiError

_MAX_DOC = 2 * 1024 * 1024
_PREFERRED = ("data", "items", "list", "records", "rows", "result")
_READ = re.compile(r"query|search|list|查询|列表", re.I)
_TEXT = re.compile(r"^(GET|POST)[ \t]+(/[^\s?#]+)(?:[ \t]+[^\r\n]*)?$", re.M)
_CREDENTIAL = re.compile(r"password|passwd|secret|token|api.?key|authorization|密码|密钥", re.I)
_PARAM = re.compile(r"\{([^{}]+)\}")
_SCAN_BUDGET: ContextVar[int] = ContextVar("api_spec_scan_budget", default=0)


@dataclass(frozen=True)
class ApiDraft:
    spec: dict[str, Any] = field(repr=False)
    format: str
    warnings: tuple[str, ...] = ()


def _safe_text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    value = re.sub(r"(?i)(?:https?|postgresql?|mysql|redis)://[^\s<>\"']+", "", value)
    value = re.sub(
        r"(?i)(?:password|passwd|token|api[_ -]?key|client[_ -]?secret|密码|密钥|令牌)"
        r"\s*[:=]\s*\S+",
        "",
        value,
    )
    value = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/-]{10,}", "", value)
    value = remove_suspected_identifiers(value)
    return value.strip()[:limit]


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError("duplicate key")
        result[k] = v
    return result


def _constant(value: str) -> Any:
    raise ValueError("nonfinite number")


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


class _StrictYaml(yaml.SafeLoader):  # type: ignore[misc]
    def construct_mapping(self, node: Any, deep: bool = False) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for raw_key, raw_value in node.value:
            key = self.construct_object(raw_key, deep=deep)
            # Numeric HTTP status codes are conventional OpenAPI YAML keys.
            if type(key) is int and 100 <= key <= 599:
                key = str(key)
            if not isinstance(key, str) or key == "<<" or key in result:
                raise ValueError("invalid mapping key")
            result[key] = self.construct_object(raw_value, deep=deep)
        return result


def _check_structure(value: object) -> None:
    stack = [(value, 0)]
    count = 0
    while stack:
        item, depth = stack.pop()
        count += 1
        if depth > 32 or count > 50000:
            raise AiError("ai_context_too_large")
        if isinstance(item, dict):
            for key, child in item.items():
                if not isinstance(key, str):
                    raise AiError("ai_input_unparsable")
                if key == "$ref" and (not isinstance(child, str) or not child.startswith("#/")):
                    raise AiError("ai_input_unparsable")
                stack.append((child, depth + 1))
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
        elif item is not None and (
            type(item) not in (str, int, float, bool)
            or (type(item) is float and not math.isfinite(item))
        ):
            raise AiError("ai_input_unparsable")


def _parse_yaml(document: str) -> dict[str, Any]:
    try:
        depth = 0
        for count, token in enumerate(yaml.scan(document)):
            if isinstance(
                token,
                (
                    yaml.tokens.BlockMappingStartToken,
                    yaml.tokens.BlockSequenceStartToken,
                    yaml.tokens.FlowMappingStartToken,
                    yaml.tokens.FlowSequenceStartToken,
                ),
            ):
                depth += 1
            elif isinstance(
                token,
                (
                    yaml.tokens.BlockEndToken,
                    yaml.tokens.FlowMappingEndToken,
                    yaml.tokens.FlowSequenceEndToken,
                ),
            ):
                depth -= 1
            if depth > 32 or count > 100000:
                raise AiError("ai_context_too_large")
            if isinstance(
                token, (yaml.tokens.AnchorToken, yaml.tokens.AliasToken, yaml.tokens.TagToken)
            ):
                raise AiError("ai_input_unparsable")
        return _mapping(yaml.load(document, Loader=_StrictYaml))  # noqa: S506 (audited SafeLoader subclass)
    except (yaml.YAMLError, ValueError, RecursionError):
        raise AiError("ai_input_unparsable") from None


def _resolve(root: dict[str, Any], node: Any) -> dict[str, Any]:
    count = _SCAN_BUDGET.get() + 1
    if count > 20000:
        raise AiError("ai_context_too_large")
    _SCAN_BUDGET.set(count)
    result = _mapping(node)
    visited: set[str] = set()
    while "$ref" in result:
        ref = result["$ref"]
        if (
            not isinstance(ref, str)
            or not ref.startswith("#/")
            or ref in visited
            or len(visited) >= 12
        ):
            raise AiError("ai_input_unparsable")
        visited.add(ref)
        current: Any = root
        for part in ref[2:].split("/"):
            key = part.replace("~1", "/").replace("~0", "~")
            if not isinstance(current, dict) or key not in current:
                raise AiError("ai_input_unparsable")
            current = current[key]
        result = _mapping(current)
    return result


def _unique(raw: str, used: set[str]) -> str:
    base = (
        "f_" + hashlib.sha256(raw.encode()).hexdigest()[:12]
        if _suspected(raw)
        else normalize(raw)[:58]
    )
    if base.startswith(("df_", "_")) or not base[0].isalpha():
        base = "f_" + base
    key = base
    for i in range(2, 1002):
        if key not in used:
            used.add(key)
            return key
        key = f"{base}_{i}"
    raise AiError("ai_input_unparsable")


def _path(raw: str) -> str:
    if not isinstance(raw, str) or len(raw) > 500 or not raw.startswith("/"):
        raise AiError("ai_input_unparsable")
    decoded = raw
    for _ in range(4):
        # Credentials live in a path segment, not the concatenation of
        # ordinary resource names and slash delimiters.
        segments = decoded.split("/")
        if (
            decoded.startswith("//")
            or any(part in (".", "..") or _suspected(part) for part in segments)
            or any(x in decoded for x in ("://", "\\", "?", "#"))
            or any(ord(c) < 33 or ord(c) == 127 for c in decoded)
        ):
            raise AiError("ai_input_unparsable")
        for index, part in enumerate(segments[:-1]):
            following = segments[index + 1]
            # A credential-named segment followed by a literal may carry
            # even a short or slash-delimited secret; no examples are copied.
            if (
                _CREDENTIAL.fullmatch(part)
                and following
                and not re.fullmatch(r"\{[A-Za-z_][A-Za-z0-9_]*\}", following)
            ):
                raise AiError("ai_input_unparsable")
        next_value = unquote(decoded)
        if next_value == decoded:
            return raw
        decoded = next_value
    # More than three percent-decoding transformations are ambiguous.
    raise AiError("ai_input_unparsable")


def _json_path(base: str, key: str) -> str:
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        return base + "." + key
    if not key or "'" in key or any(ord(c) < 32 for c in key):
        raise AiError("ai_input_unparsable")
    return base + "['" + key + "']"


def _field_type(schema: dict[str, Any]) -> str:
    typ = schema.get("type")
    if typ == "integer":
        return "integer"
    if typ == "number":
        return "float"
    if typ == "boolean":
        return "boolean"
    if typ in ("array", "object"):
        return "json"
    if schema.get("format") == "date":
        return "date"
    if schema.get("format") == "date-time":
        return "timestamptz"
    return "string"


def _parameter_type(schema: dict[str, Any]) -> str:
    typ = schema.get("type", "string")
    if typ not in ("integer", "number", "boolean", "string"):
        raise AiError("ai_input_unparsable")
    return str(typ)


def _find_array(
    root: dict[str, Any], schema: Any, path: str = "$", depth: int = 0
) -> tuple[str, dict[str, Any]] | None:
    if depth > 5:
        return None
    obj = _resolve(root, schema)
    if obj.get("type") == "array":
        return path, _resolve(root, obj.get("items"))
    props = _mapping(obj.get("properties"))
    order = [key for key in _PREFERRED if key in props] + sorted(
        key for key in props if key not in _PREFERRED
    )
    for key in order[:100]:
        child = _resolve(root, props[key])
        if child.get("type") == "array":
            return _json_path(path, key), _resolve(root, child.get("items"))
    for key in order[:100]:
        if found := _find_array(root, props[key], _json_path(path, key), depth + 1):
            return found
    return None


def _find_property(
    root: dict[str, Any], schema: Any, names: set[str], path: str = "$", depth: int = 0
) -> str | None:
    if depth > 5:
        return None
    obj = _resolve(root, schema)
    props = _mapping(obj.get("properties"))
    for key in sorted(props)[:100]:
        if key.casefold() in names:
            return _json_path(path, key)
    for key in sorted(props)[:100]:
        child = _resolve(root, props[key])
        if child.get("type") != "array" and (
            found := _find_property(root, child, names, _json_path(path, key), depth + 1)
        ):
            return found
    return None


def _response(root: dict[str, Any], operation: dict[str, Any]) -> dict[str, Any]:
    responses = _mapping(operation.get("responses"))
    for status in sorted(responses):
        if not re.fullmatch(r"2\d\d|2XX", status):
            continue
        response = _resolve(root, responses[status])
        if "schema" in response:
            return _resolve(root, response["schema"])
        contents = _mapping(response.get("content"))
        for media in sorted(contents):
            if media == "application/json" or media.endswith("+json"):
                return _resolve(root, _mapping(contents[media]).get("schema"))
    return {}


def _fields(root: dict[str, Any], item: dict[str, Any]) -> list[dict[str, Any]]:
    fields: list[dict[str, Any]] = []
    used: set[str] = set()

    def walk(schema: dict[str, Any], base: str, depth: int) -> None:
        for key, raw in sorted(_mapping(schema.get("properties")).items()):
            if len(fields) >= 200:
                return
            if _suspected(key):
                continue
            leaf = _resolve(root, raw)
            path = _json_path(base, key)
            if leaf.get("type") == "object" and leaf.get("properties") and depth < 3:
                walk(leaf, path, depth + 1)
                continue
            label = _safe_text(key, 50)
            name = _unique(key if depth == 1 else path.replace("$.", "").replace(".", "__"), used)
            fields.append({"name": name, "path": path, "type": _field_type(leaf), "label": label})

    walk(item, "$", 1)
    return fields


def _pagination(
    query_names: list[str], response: dict[str, Any], root: dict[str, Any]
) -> tuple[dict[str, Any], set[str]]:
    index = {k.casefold(): k for k in query_names}

    def choose(*keys: str) -> str | None:
        return next((index[k] for k in keys if k in index), None)

    page = choose("page", "pagenum", "pageno")
    size = choose("size", "pagesize", "limit")
    offset = choose("offset")
    cursor = choose("cursor", "next_token", "nextpagetoken")
    if offset and size:
        p = {"type": "offset", "offset_param": offset, "limit_param": size, "limit": 10}
        if total := _find_property(root, response, {"total", "totalcount"}):
            p["total_path"] = total
        return p, {offset, size}
    if page and size:
        p = {"type": "page", "page_param": page, "size_param": size, "size": 10}
        if pages := _find_property(root, response, {"totalpages", "pagecount"}):
            p["total_pages_path"] = pages
        return p, {page, size}
    if cursor:
        if path := _find_property(
            root,
            response,
            {"nextcursor", "next_cursor", "nexttoken", "next_token", "nextpagetoken", "cursor"},
        ):
            return {"type": "cursor", "cursor_param": cursor, "cursor_path": path}, {cursor}
    if link := _find_property(root, response, {"next", "nexturl", "next_url"}):
        # P112 pinned redirect/host allowlist still applies at actual runtime.
        return {"type": "next_url", "next_url_path": link}, set()
    return {"type": "none"}, set()


def _operation(
    root: dict[str, Any],
    rawpath: str,
    method: str,
    path_item: dict[str, Any],
    op: dict[str, Any],
    used: set[str],
) -> dict[str, Any]:
    rawpath = _path(rawpath)
    name = _safe_text(
        op.get("summary") or op.get("operationId") or rawpath.rstrip("/").rsplit("/", 1)[-1], 50
    )
    key = _unique(
        str(op.get("operationId") or rawpath.strip("/").replace("/", "_") or "root"), used
    )
    # Explicit schema metadata is the only input for declared params. Neither
    # example/default values nor document-provided credentials are copied.
    all_params = {}
    for item in [*path_item.get("parameters", []), *op.get("parameters", [])]:
        par = _resolve(root, item)
        if isinstance(par.get("name"), str) and isinstance(par.get("in"), str):
            all_params[(par["in"], par["name"])] = par
    response = _response(root, op)
    querynames = [name for where, name in all_params if where == "query"]
    paging, consumed = _pagination(querynames, response, root)
    props: dict[str, Any] = {}
    required = []
    query = {}
    headers = {}
    aliases = {}
    keys: set[str] = set()
    for (where, pname), par in sorted(all_params.items()):
        if where not in ("path", "query", "header"):
            continue
        if _suspected(pname):
            raise AiError("ai_input_unparsable")
        if where != "path" and (
            _CREDENTIAL.search(pname)
            or pname.casefold()
            in {"host", "cookie", "content-length", "connection", "transfer-encoding"}
        ):
            continue
        if where == "query" and pname in consumed:
            continue
        if len(props) >= 20:
            raise AiError("ai_input_unparsable")
        internal = _unique(pname, keys)
        obj = _resolve(root, par.get("schema") or par)
        typ = _parameter_type(obj)
        props[internal] = {"type": typ}
        # Restrict enum to bounded primitive values, not examples or defaults.
        if (
            isinstance(obj.get("enum"), list)
            and len(obj["enum"]) <= 50
            and all(
                type(v) in (str, int, float, bool)
                and not _CREDENTIAL.search(str(v))
                and not contains_long_identifier(str(v))
                and len(str(v)) <= 100
                for v in obj["enum"]
            )
        ):
            props[internal]["enum"] = obj["enum"]
        if where == "path" or par.get("required") is True:
            required.append(internal)
        template = "{{params." + internal + "}}"
        if where == "path":
            aliases[pname] = template
        elif where == "query":
            query[pname] = template
        else:
            headers[pname] = template
    rawpath = _PARAM.sub(lambda m: aliases.get(m[1], m[0]), rawpath)
    if re.search(r"(?<!\{)\{[^{}]+\}(?!\})", rawpath):
        raise AiError("ai_input_unparsable")
    # Body-bearing read candidates are not inferred from an arbitrary document;
    # user must approve and supply an exact body declaration before a safe POST.
    read_safe = method == "GET"
    array = _find_array(root, response)
    records, fields = ("$", []) if array is None else (array[0], _fields(root, array[1]))
    result = {
        "key": key,
        "name": name or key,
        "method": method,
        "safe": read_safe,
        "path": rawpath,
        "params": {
            "type": "object",
            "properties": props,
            "required": required,
            "additionalProperties": False,
        },
        "pagination": paging,
        "records_path": records,
        "fields": fields,
        "realtime": {"enabled": read_safe, "max_rows": 50, "max_pages": 1},
    }
    if query:
        result["query"] = query
    if headers:
        result["headers"] = headers
    return result


def _auth(
    root: dict[str, Any],
    choice: str,
    auth_name: str | None,
    username: str,
    token_url: str | None,
    client_id: str,
) -> dict[str, Any]:
    schemes = _mapping(
        _mapping(root.get("components")).get("securitySchemes") or root.get("securityDefinitions")
    )
    allowed = {
        "none",
        "bearer",
        "basic",
        "api_key_header",
        "api_key_query",
        "oauth2_client_credentials",
    }
    if choice == "auto":
        choice = "none"
        for item in schemes.values():
            scheme = _mapping(item)
            if scheme.get("type") == "apiKey" and scheme.get("in") in ("header", "query"):
                choice = "api_key_" + scheme["in"]
                auth_name = auth_name or scheme.get("name")
                break
            if scheme.get("type") == "basic" or str(scheme.get("scheme")).lower() == "basic":
                choice = "basic"
                break
            if str(scheme.get("scheme")).lower() == "bearer":
                choice = "bearer"
                break
    if choice not in allowed:
        raise AiError("ai_input_unparsable")
    if choice == "none":
        return {"type": "none"}
    if choice == "bearer":
        return {"type": "bearer", "secret": "token"}
    if choice == "basic":
        return {"type": "basic", "username": username, "secret": "password"}
    if choice.startswith("api_key_"):
        location = choice.removeprefix("api_key_")
        name = auth_name or next(
            (
                v.get("name")
                for v in map(_mapping, schemes.values())
                if v.get("type") == "apiKey" and v.get("in") == location
            ),
            None,
        )
        name = name or ("X-API-Key" if location == "header" else "api_key")
        if not isinstance(name, str) or _suspected(name):
            raise AiError("ai_input_unparsable")
        return {"type": "api_key", "in": location, "name": name, "secret": "api_key"}
    # The auth origin must be explicitly entered by the user; never import an
    # absolute token URL from untrusted documentation, even a plausible one.
    if token_url is None:
        raise AiError("ai_input_unparsable")
    return {
        "type": "oauth2_client_credentials",
        "token_url": token_url,
        "client_id": client_id,
        "secret": "client_secret",
    }


def _extract_api(
    document: str,
    base_url: str,
    *,
    doc_format: str = "auto",
    auth_type: str = "none",
    auth_name: str | None = None,
    username: str = "",
    token_url: str | None = None,
    client_id: str = "",
) -> ApiDraft:
    if (
        not isinstance(document, str)
        or not document.strip()
        or len(document.encode()) > _MAX_DOC
        or doc_format not in ("auto", "openapi", "text")
    ):
        raise AiError("ai_input_unparsable")
    try:
        base = checked_url(base_url)
        if base.query:
            raise HttpFailure("protocol_error")
    except HttpFailure:
        raise AiError("ai_input_unparsable") from None
    root: dict[str, Any] = {}
    fmt = "text"
    trimmed = document.lstrip()
    if doc_format != "text" and trimmed.startswith("{"):
        try:
            root = _mapping(
                json.loads(document, object_pairs_hook=_pairs, parse_constant=_constant)
            )
        except (ValueError, RecursionError):
            raise AiError("ai_input_unparsable") from None
        fmt = "openapi"
    elif doc_format == "openapi" or (
        doc_format != "text" and re.match(r"(?:---\s*)?(?:openapi|swagger)\s*:", trimmed)
    ):
        root = _parse_yaml(document)
        fmt = "openapi"
    if fmt == "openapi":
        _check_structure(root)
        if not (str(root.get("openapi", "")).startswith("3.") or root.get("swagger") == "2.0"):
            raise AiError("ai_input_unparsable")
    endpoints = []
    used: set[str] = set()
    warnings = []
    if fmt == "openapi":
        for path, raw in sorted(_mapping(root.get("paths")).items()):
            item = _resolve(root, raw)
            for method in ("get", "post"):
                if method not in item:
                    continue
                op = _resolve(root, item[method])
                if method == "post" and not (
                    op.get("x-df-read") is True
                    or _READ.search(
                        str(op.get("operationId", "")) + " " + str(op.get("summary", ""))
                    )
                ):
                    continue
                try:
                    ep = _operation(root, path, method.upper(), item, op, used)
                except (AiError, TypeError):
                    warnings.append("endpoint_review_required")
                    continue
                endpoints.append(ep)
                if method == "post":
                    warnings.append("post_read_requires_explicit_review")
                if len(endpoints) >= 50:
                    break
            if len(endpoints) >= 50:
                warnings.append("endpoint_limit")
                break
    else:
        for method, path in _TEXT.findall(document)[:100]:
            try:
                params = [
                    {"name": p, "in": "path", "required": True, "schema": {"type": "string"}}
                    for p in _PARAM.findall(path)
                ]
                endpoints.append(_operation({}, path, method, {}, {"parameters": params}, used))
            except AiError:
                warnings.append("endpoint_review_required")
            if len(endpoints) >= 50:
                break
        warnings.append("text_fields_require_review")
    if not endpoints:
        raise AiError("ai_input_unparsable")
    auth = _auth(root, auth_type, auth_name, username, token_url, client_id)
    # Trial defaults only to a GET endpoint. POST candidates are draft-only until
    # explicitly reviewed in the connector editor.
    first = next((ep["key"] for ep in endpoints if ep["method"] == "GET"), None)
    spec = {"spec_version": 1, "base_url": base_url, "auth": auth, "read_endpoints": endpoints}
    if first:
        spec["test_endpoint"] = first
    try:
        validate_spec(spec)
    except (SpecFailure, TypeError, ValueError):
        raise AiError("ai_input_unparsable") from None
    return ApiDraft(spec, fmt, tuple(dict.fromkeys(warnings)))


def extract_api(
    document: str,
    base_url: str,
    *,
    doc_format: str = "auto",
    auth_type: str = "none",
    auth_name: str | None = None,
    username: str = "",
    token_url: str | None = None,
    client_id: str = "",
) -> ApiDraft:
    token = _SCAN_BUDGET.set(0)
    try:
        return _extract_api(
            document,
            base_url,
            doc_format=doc_format,
            auth_type=auth_type,
            auth_name=auth_name,
            username=username,
            token_url=token_url,
            client_id=client_id,
        )
    finally:
        _SCAN_BUDGET.reset(token)


API_METADATA_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["endpoints"],
    "properties": {
        "endpoints": {
            "type": "array",
            "maxItems": 50,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["key", "name", "method", "path", "records_path", "fields"],
                "properties": {
                    "key": {"type": "string", "maxLength": 63},
                    "name": {"type": "string", "maxLength": 50},
                    "method": {"type": "string", "enum": ["GET", "POST"]},
                    "path": {"type": "string", "maxLength": 500},
                    "description": {"type": "string", "maxLength": 200},
                    "records_path": {"type": "string", "maxLength": 200},
                    "fields": {
                        "type": "array",
                        "maxItems": 200,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["name", "path", "type"],
                            "properties": {
                                "name": {"type": "string", "maxLength": 63},
                                "path": {"type": "string", "maxLength": 200},
                                "type": {
                                    "type": "string",
                                    "enum": [
                                        "string",
                                        "integer",
                                        "number",
                                        "boolean",
                                        "date",
                                        "datetime",
                                        "object",
                                        "array",
                                    ],
                                },
                                "label": {"type": "string", "maxLength": 50},
                            },
                        },
                    },
                },
            },
        }
    },
}


def fake_candidate_metadata(document: str) -> dict[str, Any]:
    """Structured fake provider output; no host or auth can originate here."""
    try:
        draft = extract_api(document, "https://example.invalid")
    except AiError:
        return {"endpoints": []}
    return {
        "endpoints": [
            {
                "key": ep["key"],
                "name": ep["name"],
                "method": ep["method"],
                "path": ep["path"],
                "records_path": ep["records_path"],
                "fields": [
                    {
                        "name": f["name"],
                        "path": f["path"],
                        "type": {
                            "float": "number",
                            "decimal": "number",
                            "timestamptz": "datetime",
                            "timestamp": "datetime",
                            "json": "object",
                        }.get(f["type"], f["type"]),
                    }
                    for f in ep["fields"]
                ],
            }
            for ep in draft.spec["read_endpoints"]
        ]
    }


def merge_metadata(draft: ApiDraft, model: dict[str, Any]) -> ApiDraft:
    """AI may only improve human-readable labels/descriptions; never routing."""
    spec = copy.deepcopy(draft.spec)
    candidates = model.get("endpoints")
    if not isinstance(candidates, list):
        return draft
    by_key = {
        item.get("key"): item
        for item in candidates
        if isinstance(item, dict) and isinstance(item.get("key"), str)
    }
    for endpoint in spec["read_endpoints"]:
        proposed = by_key.get(endpoint["key"], {})
        if name := _safe_text(proposed.get("name"), 50):
            endpoint["name"] = name
        if description := _safe_text(proposed.get("description"), 200):
            endpoint["description"] = description
        field_meta = (
            {
                f.get("name"): f
                for f in proposed.get("fields", [])
                if isinstance(f, dict) and isinstance(f.get("name"), str)
            }
            if isinstance(proposed.get("fields"), list)
            else {}
        )
        for f in endpoint["fields"]:
            if label := _safe_text(field_meta.get(f["name"], {}).get("label"), 50):
                f["label"] = label
    validate_spec(spec)
    return ApiDraft(spec, draft.format, draft.warnings)
