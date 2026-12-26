"""Reserved P2-09 history observation, explicitly not a backup inventory.

The locked 1.1 dictionary is actually witnessed (197 columns, 29 relations).
The interval/path interpretation below is still a hypothesis to compare
against the native synthetic history. It cannot authorize copying, archive
creation, deletion, restore, or cursor advance. No actual maintenance/writer
lock proof is available.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from datafoundation.store import Tx
from datafoundation.store.lake_backup_inventory import LakeInventoryInvalid
from datafoundation.store.lake_backup_refs import FileReference, inspect_catalog_shape
from datafoundation.store.lake_catalog import LakeCatalogIdentity

# From the actual locked reserved fixture dictionary, normalized WITHOUT DB
# relation OIDs/role OIDs or data values. Unknown layout is not guessed.
_LAYOUT = "7261e52ea0c8cc00218ea7a42aeaf9965d5517a694bada65ac18f9216da5eaea"
_MAX_ROWS = 100_000
_MAX_SNAPSHOT_FILE_PAIRS = 200_000


@dataclass(frozen=True)
class HistoryObservation:
    retained_snapshots: tuple[int, ...] = field(repr=False)
    # Prospective references, not complete or authorized backup evidence.
    references: tuple[FileReference, ...] = field(repr=False)
    approval_issued: bool = field(default=False, init=False)


def _id(value: object) -> int:
    if type(value) is not int or not 0 <= value < 2**63:
        raise LakeInventoryInvalid()
    return value


def _interval(row: Mapping[str, object], snapshot: int) -> bool:
    begin = _id(row["begin_snapshot"])
    raw_end = row["end_snapshot"]
    end = None if raw_end is None else _id(raw_end)
    if end is not None and begin >= end:
        raise LakeInventoryInvalid()
    # Reserved hypothesis: compare this half-open interpretation against
    # real native refs at every retained fixture snapshot before committing.
    return begin <= snapshot and (end is None or snapshot < end)


def _path(base: PurePosixPath, row: Mapping[str, object], root: PurePosixPath) -> PurePosixPath:
    flag, text = row["path_is_relative"], row["path"]
    if type(flag) is not bool or type(text) is not str or not text or len(text) > 1024:
        raise LakeInventoryInvalid()
    p = PurePosixPath(text)
    if (
        p.is_absolute() == flag
        or p.as_posix() not in {text, text.rstrip("/")}
        or any(part in {".", ".."} for part in p.parts)
    ):
        raise LakeInventoryInvalid()
    dest = base / p if flag else p
    if not dest.is_relative_to(root):
        raise LakeInventoryInvalid()
    return dest


def _index(
    rows: Sequence[Mapping[str, object]],
    key: str,
) -> dict[int, list[Mapping[str, object]]]:
    index: dict[int, list[Mapping[str, object]]] = {}
    for row in rows:
        versions = index.setdefault(_id(row[key]), [])
        if len(versions) >= 64:
            raise LakeInventoryInvalid()
        versions.append(row)
    return index


def _one(
    index: Mapping[int, list[Mapping[str, object]]],
    value: int,
    snapshot: int,
) -> Mapping[str, object]:
    active = [r for r in index.get(value, []) if _interval(r, snapshot)]
    if len(active) != 1:
        raise LakeInventoryInvalid()
    return active[0]


def candidate_union(
    identity: LakeCatalogIdentity,
    *,
    trusted_data_root: PurePosixPath,
    snapshots: list[int],
    schemas: Sequence[Mapping[str, object]],
    tables: Sequence[Mapping[str, object]],
    data: Sequence[Mapping[str, object]],
    deletes: Sequence[Mapping[str, object]],
) -> HistoryObservation:
    """Compare candidate interval/path semantics on a bounded synthetic history.

    No native or filesystem query here. Unknown nesting, absolute outside
    the trusted root, ambiguous versions, unsupported format or missing parent
    file fails closed. Approval is impossible.
    """
    if (
        not trusted_data_root.is_absolute()
        or not snapshots
        or len(snapshots) > _MAX_ROWS
        or any(_id(s) != s for s in snapshots)
        or snapshots != sorted(set(snapshots))
        or sum(map(len, (schemas, tables, data, deletes))) > _MAX_ROWS
        or len(snapshots) * (len(data) + len(deletes)) > _MAX_SNAPSHOT_FILE_PAIRS
    ):
        raise LakeInventoryInvalid()
    root = trusted_data_root / "lake" / str(identity.tenant_id)
    schema_index = _index(schemas, "schema_id")
    table_index = _index(tables, "table_id")
    observed: dict[str, FileReference] = {}
    for snap in snapshots:
        active_data: dict[int, int] = {}
        active_delete: set[int] = set()
        for is_delete, rows in ((False, data), (True, deletes)):
            for row in rows:
                if not _interval(row, snap):
                    continue
                table_id = _id(row["table_id"])
                if is_delete:
                    delete_id = _id(row["delete_file_id"])
                    if (
                        delete_id in active_delete
                        or active_data.get(_id(row["data_file_id"])) != table_id
                    ):
                        raise LakeInventoryInvalid()
                    active_delete.add(delete_id)
                    fmt = row["format"]
                else:
                    file_id = _id(row["data_file_id"])
                    if file_id in active_data:
                        raise LakeInventoryInvalid()
                    active_data[file_id] = table_id
                    fmt = row["file_format"]
                if fmt != "parquet":
                    raise LakeInventoryInvalid()
                table = _one(table_index, table_id, snap)
                schema = _one(schema_index, _id(table["schema_id"]), snap)
                if schema["parent_schema_id"] is not None:
                    raise LakeInventoryInvalid()
                base = _path(root, schema, root)
                base = _path(base, table, root)
                path = _path(base, row, root)
                ref = FileReference(
                    identity.tenant_id,
                    path.relative_to(trusted_data_root).as_posix(),
                    _id(row["file_size_bytes"]),
                )
                prior = observed.get(ref.path)
                if prior is not None and prior != ref:
                    raise LakeInventoryInvalid()
                observed[ref.path] = ref
    return HistoryObservation(tuple(snapshots), tuple(observed[k] for k in sorted(observed)))


async def observe_history(
    tx: Tx,
    identity: LakeCatalogIdentity,
    expected_database: str,
    *,
    trusted_data_root: PurePosixPath,
) -> HistoryObservation:
    """Only trusted owner same RR T, fixed column allowlist, read-only queries.

    Does not establish historical semantics, native file immutability or the
    actual cleanup/backup lock. No encryption_key or record data selected.
    """
    shape = await inspect_catalog_shape(tx, identity, expected_database)
    normalized = sorted(
        (c.relation, c.column, c.type_oid, c.ordinal, c.nullable) for c in shape.columns
    )
    digest = hashlib.sha256(
        json.dumps(normalized, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    ).hexdigest()
    if digest != _LAYOUT:
        raise LakeInventoryInvalid()
    # Identifier is derived from LakeCatalogIdentity's canonical UUID,
    # never a stored or caller-provided schema/key string.
    schema = identity.metadata_schema
    snapshots = await tx.fetch(
        f'SELECT snapshot_id FROM "{schema}".ducklake_snapshot ORDER BY snapshot_id LIMIT 100001'  # noqa: S608
    )
    schemas = await tx.fetch(
        "SELECT schema_id,begin_snapshot,end_snapshot,"  # noqa: S608
        "CASE WHEN octet_length(path)<=1024 THEN path END AS path,path_is_relative,parent_schema_id"
        f' FROM "{schema}".ducklake_schema LIMIT 100001'
    )
    tables = await tx.fetch(
        "SELECT table_id,begin_snapshot,end_snapshot,schema_id,"  # noqa: S608
        "CASE WHEN octet_length(path)<=1024 THEN path END AS path,path_is_relative"
        f' FROM "{schema}".ducklake_table LIMIT 100001'
    )
    data = await tx.fetch(
        "SELECT data_file_id,table_id,begin_snapshot,end_snapshot,"  # noqa: S608
        "CASE WHEN octet_length(path)<=1024 THEN path END AS path,path_is_relative,"
        "CASE WHEN octet_length(file_format)<=32 THEN file_format END AS file_format,"
        "file_size_bytes"
        f' FROM "{schema}".ducklake_data_file LIMIT 100001'
    )
    deletes = await tx.fetch(
        "SELECT delete_file_id,data_file_id,table_id,begin_snapshot,end_snapshot,"  # noqa: S608
        "CASE WHEN octet_length(path)<=1024 THEN path END AS path,path_is_relative,"
        "CASE WHEN octet_length(format)<=32 THEN format END AS format,file_size_bytes"
        f' FROM "{schema}".ducklake_delete_file LIMIT 100001'
    )
    if shape != await inspect_catalog_shape(tx, identity, expected_database):
        raise LakeInventoryInvalid()
    try:
        return candidate_union(
            identity,
            trusted_data_root=trusted_data_root,
            snapshots=[_id(r["snapshot_id"]) for r in snapshots],
            schemas=schemas,
            tables=tables,
            data=data,
            deletes=deletes,
        )
    except (KeyError, TypeError, ValueError):
        raise LakeInventoryInvalid() from None
