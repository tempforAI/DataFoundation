"""Reserved nullable-tail candidate projection for an earlier append body.

Only exact existing columns followed by nullable added columns are supported.
This is a pure, uncommitted projection of supplied schemas and raw input.
It does not prove prior acceptance, authority, a stream or any schema version.
No type/length widening, storage, engine evolution, admission or commit.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .push_append_shape import AppendSchema, Cell, PushShapeInvalid, _schema, check_append


@dataclass(frozen=True)
class CandidateAppendProjection:
    source_schema: AppendSchema = field(repr=False)
    target_schema: AppendSchema = field(repr=False)
    source_body_sha256: str = field(repr=False)
    source_byte_count: int
    projected_rows: tuple[tuple[Cell, ...], ...] = field(repr=False)


def project_append_candidate(
    old_schema: AppendSchema, new_schema: AppendSchema, raw: bytes
) -> CandidateAppendProjection:
    _schema(old_schema)
    _schema(new_schema)
    count = len(old_schema.columns)
    added = new_schema.columns[count:]
    if (
        not added
        or new_schema.columns[:count] != old_schema.columns
        or not all(column.nullable for column in added)
    ):
        raise PushShapeInvalid("push_schema_incompatible")
    checked = check_append(old_schema, raw)
    tail = (None,) * len(added)
    return CandidateAppendProjection(
        old_schema,
        new_schema,
        checked.body_sha256,
        checked.byte_count,
        tuple(row + tail for row in checked.rows),
    )
