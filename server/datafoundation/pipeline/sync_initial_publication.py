"""Reserved initial publication shape, no metadata write or grant creation.

Future terminal handling must obtain the actual fresh admission and source
columns under the same tenant transaction, and hold the verified native
table-writer/maintenance guard. This value cannot establish either.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from datafoundation.engine.lake_sync_initial_verify import VerifiedInitialSnapshot
from datafoundation.pipeline.sync_admission import SyncAdmission, SyncAdmissionInvalid
from datafoundation.pipeline.sync_initial_attempt import StartedInitialSync
from datafoundation.policy.decision import DatasetSpec

_DECIMAL = re.compile(r"DECIMAL\(([1-9]|[12][0-9]|3[0-8]),([0-9]|[12][0-9]|3[0-8])\)\Z")
_KEYS = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_SEMANTICS = {
    "money",
    "quantity",
    "percent",
    "duration",
    "time",
    "level",
    "category",
    "person",
    "org",
    "place",
    "code",
    "name",
    "phone",
    "email",
    "id_card",
    "bank",
    "text",
    "file",
}
# Only public/internal, non-personal reviewed inputs in this first shape.
# Later support for custom masks must propagate the full current mask policy.
_UNPROVEN_SEMANTICS = {"person", "phone", "email", "id_card", "bank", "name", "place", "file"}


@dataclass(frozen=True)
class InitialPublishedColumn:
    name: str
    logical_type: str
    engine_type: str
    sensitivity: str
    semantic_type: str | None
    is_system: bool
    source_column_id: UUID | None
    source_column_name: str | None


@dataclass(frozen=True)
class InitialPublicationShape:
    tenant_id: UUID
    target_id: UUID
    source_id: UUID
    sync_id: UUID
    run_id: UUID
    owner_id: UUID
    name: str
    native_schema_id: int
    native_table_id: int
    native_table_uuid: UUID
    snapshot_id: int
    loaded_at: datetime
    row_count: int
    actual_file_bytes: int
    columns: tuple[InitialPublishedColumn, ...] = field(repr=False)


def _logical(engine: str) -> str:
    if engine in {"TINYINT", "SMALLINT", "INTEGER", "BIGINT"}:
        return "integer"
    if engine in {"FLOAT", "DOUBLE"}:
        return "float"
    if engine == "VARCHAR":
        return "string"
    if engine in {"BOOLEAN", "DATE", "TIME", "TIMESTAMP", "TIMESTAMPTZ", "UUID"}:
        return engine.lower()
    match = _DECIMAL.fullmatch(engine)
    if match is not None and int(match[2]) <= int(match[1]):
        return engine.lower()
    raise SyncAdmissionInvalid("sync_schema_incompatible")


def prepare_initial_publication_shape(
    started: StartedInitialSync,
    observed: VerifiedInitialSnapshot,
    fresh: SyncAdmission,
    source: DatasetSpec,
) -> InitialPublicationShape:
    """Internal metadata intent only. Never converts presumed facts to success."""
    if (
        type(started) is not StartedInitialSync
        or type(observed) is not VerifiedInitialSnapshot
        or type(fresh) is not SyncAdmission
        or type(source) is not DatasetSpec
        or fresh != started.admission
        or fresh.target_dataset_id is not None
        or fresh.definition.mode != "full"
        or fresh.definition.primary_key
        or source.id != fresh.definition.source_id
        or source.tenant_id != fresh.tenant
    ):
        raise SyncAdmissionInvalid("sync_source_changed")
    witness = observed.witness
    target = witness.target
    definition = fresh.definition
    if (
        target.tenant_id != fresh.tenant
        or target.dataset_id != started.target_dataset_id
        or target.name != definition.target_name
        or witness.commit.target_id != started.target_dataset_id
        or witness.commit.run_id != fresh.run_id
        or witness.commit.definition_digest != definition.digest()
        or witness.commit.previous_rows != 0
        or witness.commit.current_rows != started.input_rows
        or observed.rows != started.input_rows
        or type(observed.file_bytes) is not int
        or not 0 <= observed.file_bytes < 2**63
        or type(observed.file_count) is not int
        or not 0 <= observed.file_count < 2**63
        or type(observed.snapshot_time) is not datetime
        or observed.snapshot_time.utcoffset() is None
        or type(witness.snapshot_id) is not int
        or not 1 <= witness.snapshot_id < 2**63
    ):
        raise SyncAdmissionInvalid("sync_commit_unconfirmed")
    cols = {c.id: c for c in source.columns if not c.removed}
    if len(cols) != sum(not c.removed for c in source.columns):
        raise SyncAdmissionInvalid("sync_schema_incompatible")
    result = []
    for defcol in definition.columns:
        actual = cols.get(defcol.source_id)
        if (
            actual is None
            or actual.name != defcol.source_name
            or not _KEYS.fullmatch(defcol.target)
            or defcol.target.startswith("df_")
            or defcol.sensitivity not in {"public", "internal"}
            or actual.sensitivity != defcol.sensitivity
            or actual.semantic_type != defcol.semantic_type
            or actual.mask_fn is not None
            or (
                defcol.semantic_type is not None
                and (
                    defcol.semantic_type not in _SEMANTICS
                    or defcol.semantic_type in _UNPROVEN_SEMANTICS
                )
            )
        ):
            raise SyncAdmissionInvalid("sync_schema_incompatible")
        result.append(
            InitialPublishedColumn(
                defcol.target,
                _logical(defcol.engine_type),
                defcol.engine_type,
                defcol.sensitivity,
                defcol.semantic_type,
                False,
                actual.id,
                actual.name,
            )
        )
    if not 1 <= len(result) <= 128 or len({c.name for c in result}) != len(result):
        raise SyncAdmissionInvalid("sync_schema_incompatible")
    # Native system columns stay hidden/secret and never inherit business lineage.
    result.extend(
        (
            InitialPublishedColumn(
                "_df_loaded_at", "timestamptz", "TIMESTAMPTZ", "secret", None, True, None, None
            ),
            InitialPublishedColumn("_df_run_id", "uuid", "UUID", "secret", None, True, None, None),
        )
    )
    return InitialPublicationShape(
        fresh.tenant,
        target.dataset_id,
        source.id,
        fresh.sync_id,
        fresh.run_id,
        definition.owner_id,
        target.name,
        target.schema_id,
        target.table_id,
        target.table_uuid,
        witness.snapshot_id,
        observed.snapshot_time,
        observed.rows,
        observed.file_bytes,
        tuple(result),
    )
