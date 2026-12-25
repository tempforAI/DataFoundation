"""Deterministic candidate ranking and metadata-only object/attribute matching.

Nothing here verifies data uniqueness, changes objects or enables synchronization.
The caller must run P114's actual identity validation and explicit dry-run later.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

_WORDS = re.compile(
    r"equipment|device|asset|customer|material|supplier|employee|dept|台账|档案|主数据|字典|清单",
    re.I,
)
_SECRET = re.compile(r"password|passwd|pwd|secret|token|salt|api[_-]?key|密码|密钥", re.I)
_CODE = re.compile(r"code|no|编码|编号", re.I)
_NUMERIC = {
    "integer",
    "bigint",
    "int",
    "smallint",
    "tinyint",
    "decimal",
    "numeric",
    "double",
    "float",
    "real",
    "number",
}
# Existing property compatibility requires a proven primitive family. New
# proposed properties use only the family keys; no ontology option/member/
# department value evidence is present in a metadata-only candidate.
_TARGETS_BY_FAMILY = {
    "text": frozenset({"text", "name", "textarea", "phone", "email"}),
    "number": frozenset({"number"}),
    "date": frozenset({"date"}),
}
_TEXT_SOURCE = {"string", "varchar", "text", "uuid", "character varying", "char"}


def _obj(raw: Any) -> dict[str, Any]:
    return raw if isinstance(raw, dict) else {}


def _items(raw: Any, limit: int) -> list[dict[str, Any]]:
    return [v for v in raw[:limit] if isinstance(v, dict)] if isinstance(raw, list) else []


def _normalize(raw: object) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", str(raw)).casefold() if c.isalnum())


def _names(value: dict[str, Any], *keys: str) -> tuple[str, ...]:
    words = []
    for key in keys:
        raw = value.get(key)
        if isinstance(raw, str):
            words.append(_normalize(raw))
        elif isinstance(raw, list):
            words.extend(_normalize(v) for v in raw[:30] if isinstance(v, str))
    return tuple(v for v in words if v)


def _similar(a: tuple[str, ...], b: tuple[str, ...]) -> float:
    result = 0.0
    for x in a:
        for y in b:
            if x == y:
                return 1.0
            if min(len(x), len(y)) >= 3 and (x in y or y in x):
                result = max(result, 0.6)
    return result


def _physical(column: dict[str, Any]) -> str | None:
    raw = (
        str(column.get("physical_type", column.get("logical_type", "")))
        .lower()
        .split("(")[0]
        .strip()
    )
    if raw in _NUMERIC or raw.startswith(("decimal", "numeric")):
        return "number"
    if raw in {
        "date",
        "timestamp",
        "timestamptz",
        "timestamp with time zone",
        "timestamp without time zone",
        "timestamp_s",
        "timestamp_ms",
        "timestamp_ns",
    }:
        return "date"
    if raw in _TEXT_SOURCE:
        return "text"
    return None


def _compatible(column: dict[str, Any], attribute: dict[str, Any]) -> bool:
    typ = attribute.get("type")
    family = _physical(column)
    if column.get("sensitivity") == "secret" or _SECRET.search(str(column.get("name", ""))):
        return False
    return isinstance(typ, str) and family is not None and typ in _TARGETS_BY_FAMILY[family]


def rank_master(dataset: dict[str, Any]) -> tuple[float, list[str]]:
    cols = _items(dataset.get("columns"), 1000)
    score = 0
    reasons = []
    if dataset.get("primary_key") or any(c.get("unique") is True for c in cols):
        score += 2
        reasons.append("有主键或唯一列元数据")
    estimate = dataset.get("row_estimate")
    if type(estimate) is int and 10 <= estimate <= 200_000:
        score += 1
        reasons.append("表规模符合台账候选")
    fanin = dataset.get("fanin")
    if type(fanin) is int and fanin >= 1:
        score += 2
        reasons.append("存在来自其他表的引用")
    if _WORDS.search(
        " ".join(str(dataset.get(k, "")) for k in ("name", "dataset", "comment", "label"))
    ):
        score += 2
        reasons.append("名称或说明符合主数据词表")
    if 5 <= len(cols) <= 80:
        score += 1
        reasons.append("字段数量符合台账候选")
    recent = dataset.get("recent_update_ratio")
    if (
        isinstance(recent, (int, float))
        and not isinstance(recent, bool)
        and 0 <= recent < 0.2
        and any(re.search(r"updated|modified|更新时间", str(c.get("name", "")), re.I) for c in cols)
    ):
        score += 1
        if len(reasons) < 5:
            reasons.append("近期变更比例较低")
    return score / 9, reasons[:5]


def master_candidates(value: dict[str, Any]) -> dict[str, Any]:
    tables = _items(value.get("datasets"), 500)
    objects = _items(value.get("objects"), 500)
    ranked = sorted(tables, key=lambda d: (-rank_master(d)[0], str(d.get("dataset", ""))))
    candidates = []
    for table in ranked[:10]:
        dataset = table.get("dataset")
        if not isinstance(dataset, str) or not dataset:
            continue
        cols = {
            c["name"]: c
            for c in _items(table.get("columns"), 1000)
            if isinstance(c.get("name"), str)
            and c.get("sensitivity") != "secret"
            and not _SECRET.search(c["name"])
            and _physical(c) is not None
        }
        if not cols:
            continue
        raw_primary = table.get("primary_key", [])
        primary = (
            [x for x in raw_primary if isinstance(x, str) and x in cols]
            if isinstance(raw_primary, list)
            else []
        )
        unique = set(primary) if len(primary) == 1 else set()
        unique |= {name for name, c in cols.items() if c.get("unique") is True}
        identity_names = sorted(
            (name for name in unique if name in cols), key=lambda n: (not bool(_CODE.search(n)), n)
        )
        if not identity_names and not 2 <= len(primary) <= 3:
            continue
        score, reasons = rank_master(table)
        name_tokens = _names(table, "name", "label", "comment") + (
            _normalize(dataset.split(".")[-1]),
        )
        best = sorted(
            objects,
            key=lambda o: (
                -_similar(name_tokens, _names(o, "key", "label", "synonyms")),
                str(o.get("key", "")),
            ),
        )
        target = next(
            (
                o
                for o in best
                if isinstance(o.get("key"), str)
                and _similar(name_tokens, _names(o, "key", "label", "synonyms")) > 0
            ),
            None,
        )
        mappings = []
        identity = []
        unmapped = []
        if target is not None:
            for prop in _items(target.get("properties"), 100):
                key = prop.get("key")
                if not isinstance(key, str):
                    continue
                matches = sorted(
                    (
                        (
                            _similar(
                                _names(c, "name", "comment", "label"),
                                _names(prop, "key", "label", "synonyms"),
                            ),
                            n,
                        )
                        for n, c in cols.items()
                        if _compatible(c, prop)
                    ),
                    key=lambda x: (-x[0], x[1]),
                )
                if (
                    matches
                    and matches[0][0] > 0
                    and (len(matches) == 1 or matches[0][0] > matches[1][0])
                ):
                    confidence, column = matches[0]
                    mappings.append(
                        {
                            "property": key,
                            "column": column,
                            "transform": "none",
                            "confidence": confidence,
                        }
                    )
                elif prop.get("required") is True:
                    unmapped.append(key)
            ident = target.get("identity", [])
            if (
                not isinstance(ident, list)
                or not 1 <= len(ident) <= 3
                or not all(isinstance(v, str) for v in ident)
            ):
                continue
            by_property = {m["property"]: m["column"] for m in mappings}
            if not all(k in by_property for k in ident):
                continue
            selected = [str(by_property[k]) for k in ident]
            if len(set(selected)) != len(selected):
                continue
            if len(selected) == 1 and selected[0] not in unique:
                continue
            if len(selected) > 1 and set(selected) != set(primary):
                continue
            identity = [{"property": k, "column": by_property[k]} for k in ident]
            obj = {"key": target["key"], "exists": True}
        else:
            key = str(table.get("name") or dataset.split(".")[-1])
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", key):
                continue
            selected = identity_names[:1] or primary
            identity = [{"property": name, "column": name} for name in selected]
            obj = {
                "key": key,
                "exists": False,
                "suggested_properties": [
                    {"label": str(c.get("label") or n)[:30], "type": _physical(c), "column": n}
                    for n, c in sorted(cols.items())[:30]
                ],
            }
        candidates.append(
            {
                "dataset": dataset,
                "score": score,
                "reasons": reasons,
                "object": obj,
                "identity": identity,
                "mappings": mappings,
                "option_maps": [],
                "unmapped_required": unmapped,
            }
        )
    return {"candidates": candidates}


MASTER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["candidates"],
    "properties": {
        "candidates": {
            "type": "array",
            "maxItems": 10,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["dataset", "score", "object", "identity", "mappings"],
                "properties": {
                    "dataset": {"type": "string", "maxLength": 200},
                    "score": {"type": "number", "minimum": 0, "maximum": 1},
                    "reasons": {
                        "type": "array",
                        "maxItems": 5,
                        "items": {"type": "string", "maxLength": 100},
                    },
                    "object": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["key", "exists"],
                        "properties": {
                            "key": {"type": "string", "maxLength": 100},
                            "exists": {"type": "boolean"},
                            "suggested_properties": {
                                "type": "array",
                                "maxItems": 30,
                                "items": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["label", "type", "column"],
                                    "properties": {
                                        "label": {"type": "string", "maxLength": 30},
                                        "type": {
                                            "type": "string",
                                            "enum": list(_TARGETS_BY_FAMILY),
                                        },
                                        "column": {"type": "string", "maxLength": 63},
                                    },
                                },
                            },
                        },
                    },
                    "identity": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 3,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["property", "column"],
                            "properties": {
                                "property": {"type": "string", "maxLength": 100},
                                "column": {"type": "string", "maxLength": 63},
                            },
                        },
                    },
                    "mappings": {
                        "type": "array",
                        "maxItems": 100,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["property", "column", "transform"],
                            "properties": {
                                "property": {"type": "string", "maxLength": 100},
                                "column": {"type": "string", "maxLength": 63},
                                "transform": {
                                    "type": "string",
                                    "enum": [
                                        "none",
                                        "trim",
                                        "to_number",
                                        "to_date",
                                        "map_options",
                                        "concat",
                                    ],
                                },
                                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                                "note": {"type": "string", "maxLength": 100},
                            },
                        },
                    },
                    "option_maps": {
                        "type": "array",
                        "maxItems": 100,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["property", "values"],
                            "properties": {
                                "property": {"type": "string", "maxLength": 100},
                                "values": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "properties": {},
                                },
                            },
                        },
                    },
                    "unmapped_required": {
                        "type": "array",
                        "maxItems": 100,
                        "items": {"type": "string", "maxLength": 100},
                    },
                },
            },
        }
    },
}
