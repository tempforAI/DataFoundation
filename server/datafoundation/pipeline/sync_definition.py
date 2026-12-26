"""Conservative first definition validator for phase-two syncs (08 §6.1).

This consumes trusted current catalog/policy data and returns only a validated
internal definition.  It does not make a source available, save metadata,
create a lake table, enqueue a job or execute SQL.  Filters, API pagination,
cron, deletes and unproven conversions remain unavailable in this initial
primitive; do not treat it as a complete implementation of SyncInput.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal
from uuid import UUID

from datafoundation.gateway.rewrite import CatalogEntry
from datafoundation.pipeline.sync_cursor import CursorKind, CursorWindow, plan_window
from datafoundation.policy.decision import ColumnSpec, Grant, PolicyPrincipal
from datafoundation.policy.model_guard import authorize_model_inputs, lineage_sensitivity

_KEY = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_DECIMAL = re.compile(r"DECIMAL\(([1-9]|[12][0-9]|3[0-8]),([0-9]|[12][0-9]|3[0-8])\)\Z")
_INTEGER_TYPES = {"TINYINT": 0, "SMALLINT": 1, "INTEGER": 2, "BIGINT": 3}
_LOGICAL = {
    "string": "VARCHAR",
    "integer": "BIGINT",
    "float": "DOUBLE",
    "boolean": "BOOLEAN",
    "date": "DATE",
    "time": "TIME",
    "timestamp": "TIMESTAMP",
    "timestamptz": "TIMESTAMPTZ",
}
_SAFE_TYPES = frozenset(_LOGICAL.values()) | frozenset(_INTEGER_TYPES) | {"FLOAT"}


class SyncDefinitionInvalid(ValueError):
    def __init__(self, code: str = "validation_failed") -> None:
        super().__init__(code)
        self.code = code


def _key(value: object) -> str:
    if not isinstance(value, str) or not _KEY.fullmatch(value) or value.startswith("df_"):
        raise SyncDefinitionInvalid()
    return value


def _bounded(value: object, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise SyncDefinitionInvalid()
    return value


def _decimal(value: str) -> tuple[int, int] | None:
    match = _DECIMAL.fullmatch(value)
    if match is None:
        return None
    p, s = int(match[1]), int(match[2])
    return (p, s) if s <= p else None


def _target_type(source: str, override: object | None) -> str:
    if source not in _SAFE_TYPES and _decimal(source) is None:
        raise SyncDefinitionInvalid("sync_schema_incompatible")
    if override is None:
        return source
    if not isinstance(override, str) or len(override) > 24:
        raise SyncDefinitionInvalid()
    requested = _LOGICAL.get(override)
    if requested is None:
        candidate = override.upper()
        if override != override.lower() or _decimal(candidate) is None:
            raise SyncDefinitionInvalid()
        requested = candidate
    if requested == source:
        return source
    if source in _INTEGER_TYPES and requested in _INTEGER_TYPES:
        if _INTEGER_TYPES[requested] >= _INTEGER_TYPES[source]:
            return requested
    if source == "FLOAT" and requested == "DOUBLE":
        return requested
    a, b = _decimal(source), _decimal(requested)
    if a is not None and b is not None:
        if b[1] >= a[1] and b[0] - b[1] >= a[0] - a[1]:
            return requested
    raise SyncDefinitionInvalid("sync_schema_incompatible")


def _cursor_kind(engine_type: str) -> CursorKind:
    if engine_type in _INTEGER_TYPES:
        return "integer"
    if engine_type == "DATE":
        return "date"
    if engine_type == "TIMESTAMP":
        return "timestamp"
    if engine_type == "TIMESTAMPTZ":
        return "timestamptz"
    raise SyncDefinitionInvalid("sync_cursor_invalid")


@dataclass(frozen=True)
class SyncColumn:
    source_id: UUID
    source_name: str = field(repr=False)
    target: str = field(repr=False)
    engine_type: str
    sensitivity: str
    semantic_type: str | None


@dataclass(frozen=True)
class SyncDefinition:
    tenant_id: UUID
    owner_id: UUID
    source_id: UUID
    source_generation: str = field(repr=False)
    target_name: str = field(repr=False)
    mode: Literal["full", "incremental", "merge"]
    wildcard: bool
    columns: tuple[SyncColumn, ...] = field(repr=False)
    primary_key: tuple[str, ...] = field(repr=False)
    cursor_source_id: UUID | None
    initial_window: CursorWindow | None = field(repr=False)
    lookback: object | None = field(repr=False)
    chunk_rows: int
    max_rows_per_run: int
    timeout_seconds: int

    def digest(self) -> str:
        """Stable binding for commit reconciliation, not authorization."""
        payload = {
            "v": 1,
            "tenant": str(self.tenant_id),
            "owner": str(self.owner_id),
            "source": str(self.source_id),
            "source_generation": self.source_generation,
            "target": self.target_name,
            "mode": self.mode,
            "wildcard": self.wildcard,
            "columns": [
                [
                    str(c.source_id),
                    c.source_name,
                    c.target,
                    c.engine_type,
                    c.sensitivity,
                    c.semantic_type,
                ]
                for c in self.columns
            ],
            "primary_key": self.primary_key,
            "cursor": str(self.cursor_source_id) if self.cursor_source_id is not None else None,
            "initial": self.initial_window.checkpoint.encoded()
            if self.initial_window is not None
            else None,
            "lookback": self.lookback,
            "chunk_rows": self.chunk_rows,
            "max_rows_per_run": self.max_rows_per_run,
            "timeout_seconds": self.timeout_seconds,
        }
        return hashlib.sha256(
            json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode(
                "ascii"
            )
        ).hexdigest()


def prepare_definition(
    raw: Mapping[str, object],
    *,
    entry: CatalogEntry,
    owner: PolicyPrincipal,
    features: frozenset[str],
    grants: tuple[Grant, ...],
    now: datetime,
    eligible_columns: frozenset[UUID],
    source_generation: str,
) -> SyncDefinition:
    """Validate the initial supported shape and reuse actual source policy.

    The future caller must derive eligible columns/current generation from
    locked dataset/source/discovery records, excluding removed, system and
    classification-pending columns. No user-controlled generation is accepted
    by a route (none is registered). The same authorization and native identity
    must be verified again before every execution/commit.
    """
    dataset = entry.dataset
    allowed_fields = {
        "target_name",
        "mode",
        "columns",
        "primary_key",
        "cursor",
        "chunk_rows",
        "max_rows_per_run",
        "timeout_seconds",
        "filter",
        "delete_detection",
        "schedule",
    }
    if (
        set(raw) - allowed_fields
        or not isinstance(source_generation, str)
        or not _DIGEST.fullmatch(source_generation)
    ):
        raise SyncDefinitionInvalid()
    if (
        owner.kind != "member"
        or not isinstance(owner.user_id, UUID)
        or owner.tenant_id != dataset.tenant_id
        or "df.pipeline.manage" not in features
        or now.utcoffset() is None
    ):
        raise SyncDefinitionInvalid("permission_denied")
    if (
        dataset.kind != "federated"
        or entry.required_filters
        or entry.api_requires_parameters
        or raw.get("filter", "") != ""
        or raw.get("delete_detection", {"mode": "none"}) != {"mode": "none"}
        or raw.get("schedule", {"type": "manual"}) != {"type": "manual"}
    ):
        # Do not bypass an authorization predicate or pretend unsupported API,
        # delete or scheduling behavior is available.
        raise SyncDefinitionInvalid()
    target = _key(raw.get("target_name"))
    mode: Literal["full", "incremental", "merge"]
    if raw.get("mode") == "full":
        mode = "full"
    elif raw.get("mode") == "incremental":
        mode = "incremental"
    elif raw.get("mode") == "merge":
        mode = "merge"
    else:
        raise SyncDefinitionInvalid()
    if len(dataset.columns) > 5000:
        raise SyncDefinitionInvalid()
    active = tuple(c for c in dataset.columns if not c.removed and not c.name.startswith("_df_"))
    if any(not _KEY.fullmatch(c.name) or c.name.startswith("df_") for c in active):
        # No silently omitted business columns from a wildcard definition.
        raise SyncDefinitionInvalid("sync_schema_incompatible")
    by_name = {c.name: c for c in active}
    if len(active) != len(by_name) or len({c.id for c in active}) != len(active):
        raise SyncDefinitionInvalid()
    columns_raw = raw.get("columns", "*")
    wildcard = columns_raw == "*"
    selections: list[tuple[ColumnSpec, str, object | None]] = []
    if wildcard:
        # A new/pending column is not silently approved by '*'.  This primitive
        # refuses until current metadata approval; the future evolution worker
        # must implement the explicit addition policy with fresh authorization.
        selections = [(c, c.name, None) for c in active]
    elif type(columns_raw) is list and 1 <= len(columns_raw) <= 5000:
        for mapping in columns_raw:
            if type(mapping) is not dict or not {"source", "target"} <= set(mapping) <= {
                "source",
                "target",
                "type",
            }:
                raise SyncDefinitionInvalid()
            col = by_name.get(_key(mapping["source"]))
            if col is None:
                raise SyncDefinitionInvalid("sync_schema_incompatible")
            if "type" in mapping and not isinstance(mapping["type"], str):
                raise SyncDefinitionInvalid()
            selections.append((col, _key(mapping["target"]), mapping.get("type")))
    else:
        raise SyncDefinitionInvalid()
    source_ids = frozenset(c.id for c, _, _ in selections)
    if (
        not selections
        or len(source_ids) != len(selections)
        or not source_ids <= eligible_columns
        or len({name for _, name, _ in selections}) != len(selections)
    ):
        raise SyncDefinitionInvalid("sync_schema_incompatible")
    authorize_model_inputs(owner, {dataset.id: dataset}, {dataset.id: source_ids}, grants, now)
    columns = []
    for c, name, override in selections:
        lineage = lineage_sensitivity((c,))
        columns.append(
            SyncColumn(
                c.id,
                c.name,
                name,
                _target_type(c.engine_type, override),
                lineage.sensitivity,
                lineage.semantic_type,
            )
        )
    primary_raw = raw.get("primary_key", [])
    if type(primary_raw) is not list or len(primary_raw) > len(columns):
        raise SyncDefinitionInvalid()
    primary = tuple(_key(key) for key in primary_raw)
    if (
        len(set(primary)) != len(primary)
        or not set(primary) <= {c.target for c in columns}
        or (mode == "merge" and not primary)
    ):
        raise SyncDefinitionInvalid()
    cursor = raw.get("cursor")
    cursor_id: UUID | None = None
    window: CursorWindow | None = None
    lookback: object | None = None
    if mode == "full":
        if cursor is not None:
            raise SyncDefinitionInvalid()
    else:
        if type(cursor) is not dict or not {"column", "initial_value"} <= set(cursor) <= {
            "column",
            "initial_value",
            "lookback",
        }:
            raise SyncDefinitionInvalid()
        col = by_name.get(_key(cursor["column"]))
        if (
            col is None
            or col.id not in source_ids
            or (mode == "incremental" and "lookback" in cursor)
        ):
            raise SyncDefinitionInvalid("sync_cursor_invalid")
        cursor_id = col.id
        selected = next(c for c in columns if c.source_id == cursor_id)
        if selected.engine_type != col.engine_type:
            raise SyncDefinitionInvalid("sync_cursor_invalid")
        lookback = cursor.get("lookback")
        if mode == "merge" and lookback is None:
            lookback = (
                0
                if _cursor_kind(col.engine_type) == "integer"
                else ("0 days" if col.engine_type == "DATE" else "0 seconds")
            )
        window = plan_window(
            mode,
            _cursor_kind(col.engine_type),
            initial=cursor["initial_value"],
            previous=None,
            lookback=lookback,
        )
    return SyncDefinition(
        owner.tenant_id,
        owner.user_id,
        dataset.id,
        source_generation,
        target,
        mode,
        wildcard,
        tuple(columns),
        primary,
        cursor_id,
        window,
        lookback,
        _bounded(raw.get("chunk_rows", 1_000_000), 10_000, 10_000_000),
        _bounded(raw.get("max_rows_per_run", 50_000_000), 1, 2**63 - 1),
        _bounded(raw.get("timeout_seconds", 7200), 60, 43200),
    )
