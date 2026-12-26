"""Narrow metadata identity for real server-persisted native sync system columns.

A persisted identity is not a mount or authorization. Only a future actual
current native mount owner can independently compare the native catalog/table
identity and produce a witness; this module does not open/register a lake.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from uuid import UUID

_NAME = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
SYSTEM_TYPES = {"_df_loaded_at": "TIMESTAMPTZ", "_df_run_id": "UUID"}


@dataclass(frozen=True)
class NativeSystemIdentity:
    tenant: UUID
    dataset: UUID
    name: str = field(repr=False)
    schema_id: int
    table_id: int
    table_uuid: UUID
    snapshot_id: int

    def __post_init__(self) -> None:
        if (
            any(
                type(v) is not UUID or v.int == 0
                for v in (self.tenant, self.dataset, self.table_uuid)
            )
            or type(self.name) is not str
            or not _NAME.fullmatch(self.name)
            or any(
                type(v) is not int or not 1 <= v < 2**63
                for v in (self.schema_id, self.table_id, self.snapshot_id)
            )
        ):
            raise ValueError("native system identity unavailable")


def parse_persisted_native(
    tenant: UUID,
    dataset: UUID,
    name: str,
    raw: object,
    pin: object,
) -> NativeSystemIdentity | None:
    """Only the initial publication's exact persisted physical JSON layout."""
    try:
        if type(raw) is not str or len(raw) > 1024 or type(pin) is not int:
            return None
        doc = json.loads(raw)
        if type(doc) is not dict or set(doc) != {"native_identity"}:
            return None
        value = doc["native_identity"]
        if type(value) is not dict or set(value) != {"schema_id", "table_id", "table_uuid"}:
            return None
        raw_uuid = value["table_uuid"]
        if type(raw_uuid) is not str:
            return None
        table_uuid = UUID(raw_uuid)
        if str(table_uuid) != raw_uuid:
            return None
        return NativeSystemIdentity(
            UUID(str(tenant)),
            UUID(str(dataset)),
            name,
            value["schema_id"],
            value["table_id"],
            table_uuid,
            pin,
        )
    except (ValueError, TypeError, AttributeError):
        return None


@dataclass(frozen=True)
class NativeSystemMountWitness:
    """Reserved trusted mount comparison input; not an evidence-producing API.

    No current registry/entrypoint emits this witness. Tests can construct
    synthetic examples; that does not establish actual native availability.
    Future producer must independently observe actual immutable native
    identity and generation and compare current persisted binding.
    """

    observed: NativeSystemIdentity
    generation: int

    def __post_init__(self) -> None:
        if (
            type(self.observed) is not NativeSystemIdentity
            or type(self.generation) is not int
            or not 0 <= self.generation < 2**63
        ):
            raise ValueError("native mount unavailable")
