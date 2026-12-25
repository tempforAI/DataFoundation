"""Stored master mapping and schedule codecs.

Moved unchanged from the coordinator to keep service orchestration bounded.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from datafoundation.connect.master_sync.mapping import (
    DeletePolicy,
    FieldMapping,
    IdentityPart,
    MappingError,
    MappingSpec,
    Transform,
)
from datafoundation.jobs.schedule import ScheduleError, validate_cron
from datafoundation.store.db import Row


def _raw(value: object) -> object:
    return json.loads(value) if isinstance(value, str) else value


def _dict(value: object) -> Mapping[str, object]:
    raw = _raw(value)
    if not isinstance(raw, dict) or not all(isinstance(k, str) for k in raw):
        raise MappingError()
    return raw


def _string(value: object) -> str:
    if not isinstance(value, str):
        raise MappingError()
    return value


def _column(value: object) -> str | tuple[str, ...] | Mapping[str, str]:
    if isinstance(value, str):
        return value
    if isinstance(value, list) and value and all(isinstance(x, str) for x in value):
        return tuple(value)
    if isinstance(value, dict) and all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        return dict(value)
    raise MappingError()


def parse_spec(row: Row, tenant: UUID) -> MappingSpec:
    identity = _dict(row["identity"])
    parts = identity.get("parts")
    if set(identity) != {"mode", "parts"} or not isinstance(parts, list):
        raise MappingError()
    ip = []
    for raw in parts:
        item = _dict(raw)
        if set(item) != {"property", "column"}:
            raise MappingError()
        ip.append(IdentityPart(_string(item["property"]), _string(item["column"])))
    field_rows = _raw(row["fields"])
    if not isinstance(field_rows, list):
        raise MappingError()
    fields = []
    for raw in field_rows:
        item = _dict(raw)
        if not set(item) <= {"property", "column", "constant", "transform"} or (
            "column" in item
        ) == ("constant" in item):
            raise MappingError()
        transform = None
        if item.get("transform") is not None:
            tr = _dict(item["transform"])
            transform = Transform(
                _string(tr.get("kind")), {k: v for k, v in tr.items() if k != "kind"}
            )
        fields.append(
            FieldMapping(
                _string(item.get("property")),
                _column(item["column"]) if "column" in item else None,
                item.get("constant"),
                "constant" in item,
                transform,
            )
        )
    delete = _dict(row["delete_policy"])
    mode = _string(delete.get("mode"))
    if mode == "none" and set(delete) == {"mode"}:
        policy = DeletePolicy()
    elif mode == "mark":
        mark = _dict(delete.get("mark"))
        if set(mark) != {"property", "value"} or not set(delete) <= {
            "mode",
            "mark",
            "unmark_value",
        }:
            raise MappingError()
        policy = DeletePolicy(
            mode, _string(mark["property"]), mark["value"], delete.get("unmark_value")
        )
    else:
        raise MappingError()
    if (
        not isinstance(row["id"], UUID)
        or not isinstance(row["source_dataset_id"], UUID)
        or not isinstance(row["owner_id"], UUID)
        or type(row["batch_size"]) is not int
        or type(row["enabled"]) is not bool
    ):
        raise MappingError()
    return MappingSpec(
        tenant,
        row["id"],
        _string(row["key"]),
        _string(row["name"]),
        row["source_dataset_id"],
        _string(row["object_type"]),
        _string(identity["mode"]),
        tuple(ip),
        tuple(fields),
        row["owner_id"],
        row["batch_size"],
        _string(row["filter"]),
        policy,
        row["enabled"],
    )


def schedule_document(
    value: Mapping[str, object],
    now: datetime,
    min_interval: int,
) -> dict[str, object]:
    if value == {"type": "manual"}:
        return dict(value)
    if set(value) != {"type", "cron", "timezone"} or value["type"] != "cron":
        raise MappingError("schedule_cron_invalid")
    try:
        timezone = _string(value["timezone"])
        zone = ZoneInfo(timezone)
        expr = validate_cron(
            _string(value["cron"]), min_interval_seconds=min_interval, zone=zone, now=now
        )
    except ScheduleError as exc:
        raise MappingError(exc.code) from exc
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise MappingError("schedule_cron_invalid") from exc
    return {"type": "cron", "cron": expr, "timezone": timezone}
