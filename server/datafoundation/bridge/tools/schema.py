"""P1-15 tool catalogue definitions and strict, identity-free arguments."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any


def text(maximum: int, description: str) -> dict[str, object]:
    return {"type": "string", "minLength": 1, "maxLength": maximum, "description": description}


def count(maximum: int) -> dict[str, object]:
    return {"type": "integer", "minimum": 1, "maximum": maximum}


def array(items: dict[str, object], maximum: int) -> dict[str, object]:
    return {"type": "array", "items": items, "maxItems": maximum}


def tool(
    name: str,
    title: str,
    description: str,
    props: dict[str, object],
    required: list[str],
    *,
    proposal: bool = False,
) -> dict[str, Any]:
    return {
        "name": name,
        "title": title,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": props,
            "required": required,
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": not proposal,
            "destructiveHint": proposal,
            "idempotentHint": not proposal,
            "openWorldHint": proposal,
        },
        "_meta": {
            "zens/side_effect": "proposal" if proposal else "none",
            "zens/description_version": 1,
        },
    }


DEFINITIONS = {
    "catalog_search": tool(
        "catalog_search",
        "查找数据",
        "按业务关键词查找你有权发现的数据集。",
        {
            "query": text(200, "业务说法或关键词"),
            "kinds": array(
                {"type": "string", "enum": ["metric", "dataset", "dimension", "api", "action"]}, 5
            ),
            "limit": count(20),
        },
        ["query"],
    ),
    "dataset_describe": tool(
        "dataset_describe",
        "查看数据集",
        "查看有权发现的数据集及列，不猜表名。",
        {
            "dataset": text(200, "逻辑名或中文名"),
            "columns": array(text(100, "列名"), 50),
            "include_sample": {"type": "boolean"},
        },
        ["dataset"],
    ),
    "sql_query": tool(
        "sql_query",
        "SQL 查询",
        "执行单条只读 SQL，按你的数据权限处理。",
        {
            "sql": text(20000, "SELECT 或 WITH"),
            "purpose": text(200, "查询目的"),
            "max_rows": count(200),
        },
        ["sql", "purpose"],
    ),
    "api_fetch": tool(
        "api_fetch",
        "接口取数",
        "按权限读取接口类数据集。",
        {
            "dataset": text(200, "逻辑名或中文名"),
            "params": {"type": "object"},
            "max_rows": count(200),
        },
        ["dataset"],
    ),
    "action_propose": tool(
        "action_propose",
        "提议动作",
        "仅生成待确认的动作预览，不立即写入。确认前不要说已经办好。",
        {
            "action": text(100, "动作 key 或中文名"),
            "params": {"type": "object"},
            "reason": text(200, "用户想做这件事的意图"),
        },
        ["action", "params", "reason"],
        proposal=True,
    ),
}


def definition(name: str) -> dict[str, Any]:
    return deepcopy(DEFINITIONS[name])


def validate_args(name: str, raw: Mapping[str, Any]) -> dict[str, Any]:
    schema = DEFINITIONS[name]["inputSchema"]
    props = schema["properties"]
    result = {key: val for key, val in raw.items() if key in props}
    if not set(schema["required"]) <= result.keys():
        raise ValueError("missing parameter")

    def check(value: Any, rule: dict[str, Any]) -> None:
        typ = rule["type"]
        if typ == "string":
            if not isinstance(value, str) or not rule.get("minLength", 0) <= len(value) <= rule.get(
                "maxLength", 1000
            ):
                raise ValueError("invalid string")
            if "enum" in rule and value not in rule["enum"]:
                raise ValueError("invalid enum")
        elif typ == "integer":
            if type(value) is not int or not rule["minimum"] <= value <= rule["maximum"]:
                raise ValueError("invalid integer")
        elif typ == "array":
            if not isinstance(value, list) or len(value) > rule["maxItems"]:
                raise ValueError("invalid array")
            for item in value:
                check(item, rule["items"])
        elif typ == "boolean" and type(value) is not bool:
            raise ValueError("invalid boolean")
        elif typ == "object" and not isinstance(value, dict):
            raise ValueError("invalid object")

    for key, value in result.items():
        check(value, props[key])
    return result
