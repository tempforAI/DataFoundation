"""Complete-input duplicate detection and deterministic bounded master-sync batch plans."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from datafoundation.connect.master_sync.conversion import (
    ConversionContext,
    identity_data,
    payload_data,
)
from datafoundation.connect.master_sync.mapping import (
    MappingError,
    ValidatedMapping,
    mapping_digest,
)

MAX_SOURCE_ROWS = 1_000_000
MAX_PROBLEMS = 5000
MAX_REQUEST_BYTES = 1024 * 1024
MAX_PLAN_BYTES = 128 * 1024 * 1024


@dataclass(frozen=True)
class Problem:
    row_number: int | None
    code: str
    property_key: str = ""
    identity_digest: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True)
class PreparedRow:
    row_number: int
    identity_digest: bytes
    payload_digest: bytes
    data: Mapping[str, object] = field(repr=False)


@dataclass(frozen=True)
class KnownState:
    payload_digest: bytes
    marked_deleted: bool = False


@dataclass(frozen=True)
class RunPlan:
    rows: tuple[PreparedRow, ...] = field(repr=False)
    source_rows: int
    invalid_rows: int
    duplicate_rows: int
    unchanged_skipped: int
    missing_in_source: int
    problems: tuple[Problem, ...]
    problems_count: int
    fingerprint: bytes
    # Only complete, identity-valid input can be used by an eventual mark phase.
    missing_digests: tuple[bytes, ...] = field(default=(), repr=False)
    identity_complete: bool = True
    seen_digests: tuple[bytes, ...] = field(default=(), repr=False)
    full: bool = False


def _body_size(match: str, values: Iterable[PreparedRow]) -> int:
    body = {"match": match, "items": [{"data": dict(v.data)} for v in values], "dry_run": False}
    return len(
        json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    )


def build_plan(
    mapping: ValidatedMapping,
    rows: Iterable[Mapping[str, object]],
    ctx: ConversionContext,
    known: Mapping[bytes, KnownState],
    *,
    full: bool = False,
    row_limit: int = MAX_SOURCE_ROWS,
    byte_limit: int = MAX_PLAN_BYTES,
) -> RunPlan:
    """No outbound effects: scan the entire bounded input before emitting any batch.

    A later streaming/spooled engine must preserve the same complete-input proof;
    oversized plans fail closed before the first upsert, not partially.
    """
    if not 1 <= row_limit <= MAX_SOURCE_ROWS or not 1 <= byte_limit <= MAX_PLAN_BYTES:
        raise MappingError("source_too_large")
    candidates: dict[bytes, PreparedRow] = {}
    seen: dict[bytes, tuple[int, int]] = {}
    duplicates: set[bytes] = set()
    problems: list[Problem] = []
    count = invalid = problem_count = size = 0
    identities_complete = True
    fingerprint = hashlib.sha256()
    fingerprint.update(mapping_digest(mapping.spec))
    fingerprint.update(
        json.dumps(
            [
                str(mapping.spec.tenant_id),
                str(mapping.spec.id),
                str(mapping.spec.source_dataset_id),
                mapping.spec.object_type,
                mapping.match,
                str(mapping.spec.owner_id),
                mapping.spec.filter_sql,
                mapping.spec.batch_size,
                full,
            ],
            separators=(",", ":"),
        ).encode()
    )

    def problem(p: Problem) -> None:
        nonlocal problem_count
        problem_count += 1
        if len(problems) < MAX_PROBLEMS:
            problems.append(p)

    for count, row in enumerate(rows, 1):
        if count > row_limit:
            raise MappingError("source_too_large")
        try:
            identity, digest = identity_data(mapping, row, ctx)
        except MappingError as exc:
            invalid += 1
            identities_complete = False
            problem(Problem(count, exc.code, exc.property_key))
            continue
        first, occurrences = seen.get(digest, (count, 0))
        seen[digest] = first, occurrences + 1
        if occurrences:
            if digest not in duplicates:
                duplicates.add(digest)
                problem(Problem(first, "identity_duplicated_in_source", identity_digest=digest))
            problem(Problem(count, "identity_duplicated_in_source", identity_digest=digest))
            previous = candidates.pop(digest, None)
            if previous is not None:
                size -= _body_size(mapping.match, (previous,))
            # Do not send either duplicate even if one row has an otherwise valid payload.
            continue
        try:
            data, payload = payload_data(mapping, row, identity, ctx)
            candidate = PreparedRow(count, digest, payload, data)
            encoded = _body_size(mapping.match, (candidate,))
            if encoded > MAX_REQUEST_BYTES:
                raise MappingError("payload_too_large")
        except MappingError as exc:
            invalid += 1
            problem(Problem(count, exc.code, exc.property_key, digest))
            continue
        size += encoded
        if size > byte_limit:
            raise MappingError("source_too_large")
        candidates[digest] = candidate
    # A failed/short source reader raises instead of returning a partial plan.
    duplicate_count = sum(seen[key][1] for key in duplicates)
    unchanged = 0
    sends: list[PreparedRow] = []
    for key in sorted(seen):
        occurrence = seen[key][1]
        fingerprint.update(key)
        fingerprint.update(occurrence.to_bytes(8, "big"))
        planned = candidates.get(key)
        if planned is None:
            fingerprint.update(bytes(32))
            continue
        fingerprint.update(planned.payload_digest)
        prior = known.get(key)
        if (
            not full
            and prior is not None
            and not prior.marked_deleted
            and (prior.payload_digest == planned.payload_digest)
        ):
            unchanged += 1
        else:
            sends.append(planned)
    fingerprint.update(count.to_bytes(8, "big"))
    fingerprint.update(invalid.to_bytes(8, "big"))
    missing = tuple(sorted(known.keys() - seen.keys()))
    return RunPlan(
        tuple(sends),
        count,
        invalid,
        duplicate_count,
        unchanged,
        len(missing),
        tuple(problems),
        problem_count,
        fingerprint.digest(),
        missing if identities_complete else (),
        identities_complete,
        tuple(sorted(seen)),
        full,
    )


def batches(
    plan: RunPlan,
    match: str,
    size: int,
    *,
    checkpoint: bytes | None = None,
) -> Iterable[tuple[PreparedRow, ...]]:
    if not 1 <= size <= 500 or checkpoint is not None and len(checkpoint) != 32:
        raise MappingError()
    current: list[PreparedRow] = []
    base_size = _body_size(match, ())
    used = base_size
    # Checkpoint is safe only with the identical plan fingerprint persisted by caller.
    for row in plan.rows:
        if checkpoint is not None and row.identity_digest <= checkpoint:
            continue
        item_size = _body_size(match, (row,)) - base_size
        if base_size + item_size > MAX_REQUEST_BYTES:
            raise MappingError("payload_too_large")
        if current and (len(current) >= size or used + 1 + item_size > MAX_REQUEST_BYTES):
            yield tuple(current)
            current = []
            used = base_size
        used += item_size + (1 if current else 0)
        current.append(row)
    if current:
        yield tuple(current)
