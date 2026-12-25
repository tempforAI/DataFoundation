"""Metadata-only server admission for a bounded immutable file mapping.

No native scan, sample, result preparation, or promise that a queued job will
succeed. The worker still proves complete input, bytes and current authority
before its first and every subsequent actual write.
"""

from datetime import datetime
from pathlib import Path

from datafoundation.connect.master_sync.coordinator import SourceRead
from datafoundation.connect.master_sync.file_reader import (
    MAX_FILE_SNAPSHOT_BYTES,
    Limits,
    check_supported_source,
)
from datafoundation.connect.master_sync.mapping import (
    MappingError,
    MappingSpec,
    ValidatedMapping,
    _refs,
    _source_family,
    _transform_refs,
)
from datafoundation.gateway.file_publisher import collect_file_entries
from datafoundation.gateway.rewrite import GatewayError
from datafoundation.policy.decision import DatasetSpec, PolicyError, PolicyPrincipal
from datafoundation.policy.model_guard import authorize_model_inputs
from datafoundation.policy.repository import Snapshot
from datafoundation.store import Tx


class FileAdmissionReader:
    def __init__(self, data_dir: Path, *, limits: Limits | None = None) -> None:
        self.data_dir, self.limits = data_dir, limits or Limits()

    async def verify_filter(self, dataset: DatasetSpec, expression: str) -> frozenset[str]:
        if expression:
            raise MappingError("filter_not_verified")
        return frozenset()

    async def read(self, mapping: ValidatedMapping, owner: PolicyPrincipal) -> SourceRead:
        raise MappingError("source_job_required")

    async def check(
        self,
        tx: Tx,
        spec: MappingSpec,
        current: Snapshot,
        features: frozenset[str],
        now: datetime,
        validated: ValidatedMapping | None = None,
    ) -> None:
        """Check metadata and owner rights inside caller's tenant transaction."""
        owner = current.principal
        if (
            owner.tenant_id != spec.tenant_id
            or owner.user_id != spec.owner_id
            or "df.master_sync.manage" not in features
        ):
            raise MappingError("permission_denied")
        if spec.filter_sql:
            raise MappingError("filter_not_verified")
        if spec.delete_policy.mode != "none":
            raise MappingError("delete_mark_requires_sealed_identity")
        ds = next((d for d in current.datasets if d.id == spec.source_dataset_id), None)
        if ds is None:
            raise MappingError("source_snapshot_changed")
        # Persisted mappings were validated at save, but a queue request must
        # recheck every actual input reference without a remote ontology call.
        # The worker validates the full actual ontology again before a write.
        refs = {part.column for part in spec.identity_parts}
        for field in spec.fields:
            refs.update(_refs(field))
            refs.update(_transform_refs(field.transform))
        columns = {c.name: c for c in ds.columns if not c.removed}
        if not refs or not refs <= columns.keys():
            raise MappingError("mapping_changed")
        families = {name: _source_family(columns[name].engine_type) for name in refs}
        required = frozenset(columns[name].id for name in refs)
        check_supported_source(spec, families)
        if validated is not None and (
            validated.spec != spec
            or dict(validated.source_columns) != families
            or validated.required_column_ids != required
        ):
            raise MappingError("mapping_changed")
        try:
            authorize_model_inputs(owner, {ds.id: ds}, {ds.id: required}, current.grants, now)
        except PolicyError:
            raise MappingError("permission_denied") from None
        try:
            entries, _, _ = await collect_file_entries(tx, spec.tenant_id, current, self.data_dir)
        except GatewayError:
            raise MappingError("source_incomplete") from None
        item = entries.get(f"{ds.space}.{ds.name}")
        if item is None or item.file is None or item.entry.dataset != ds:
            raise MappingError("source_snapshot_changed")
        if item.entry.required_filters or item.entry.api_requires_parameters:
            raise MappingError("filter_not_verified")
        count = item.entry.row_estimate
        # Registered file ingest records its actual row count. Unknown or
        # oversized metadata cannot admit this initial bounded subset; even
        # valid metadata is not a complete-input proof.
        if type(count) is not int or count < 0:
            raise MappingError("source_incomplete")
        if (
            item.file.identity.size > MAX_FILE_SNAPSHOT_BYTES
            or count > self.limits.max_rows
            or count * len(required) > self.limits.max_cells
        ):
            raise MappingError("source_too_large")
