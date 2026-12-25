"""P2-09 candidate atoms, not a backup producer or an authorization gate.

Reference-table contents and historical visibility rules require the actual
locked native witness before a query can be pinned. We inspect only the
PostgreSQL dictionary here. In particular, a current native list_files query
on its own connection is NOT a witness for the owner's exported snapshot T.
No archive creation, metadata/file mutation, or restore is provided.
"""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass, field
from uuid import UUID

from datafoundation.store.db import Tx
from datafoundation.store.lake_backup_inventory import LakeFile, LakeInventoryInvalid
from datafoundation.store.lake_catalog import LakeCatalogIdentity

_MAX_COLUMNS = 8192
_CHUNK = 1024 * 1024
_MAX_ATOM_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class CatalogColumn:
    relation_oid: int
    relation: str
    column: str
    type_oid: int
    ordinal: int
    nullable: bool


@dataclass(frozen=True)
class CatalogShape:
    database_oid: int
    schema_oid: int
    owner_oid: int
    columns: tuple[CatalogColumn, ...] = field(repr=False)


async def inspect_catalog_shape(
    tx: Tx, identity: LakeCatalogIdentity, expected_database: str
) -> CatalogShape:
    """Dictionary-only diagnostic, called inside the trusted owner RR tx.

    Compare an actual native-derived, pinned layout in a later candidate.
    This does not select any table payload, prove retention semantics, prove
    snapshot/backup locks, or issue an inventory. Callers cannot use its
    relation/column names to construct arbitrary SQL.
    """
    row = await tx.fetchrow(
        """SELECT d.oid::bigint AS database_oid,n.oid::bigint AS schema_oid,
                  r.oid::bigint AS owner_oid,r.rolsuper,r.rolbypassrls,
                  r.rolcreatedb,r.rolcreaterole,
                  current_setting('transaction_isolation') AS isolation
             FROM pg_catalog.pg_database d
             JOIN pg_catalog.pg_namespace n ON n.nspname=$1
             JOIN pg_catalog.pg_roles r ON r.rolname=$2 AND r.oid=n.nspowner
            WHERE d.datname=current_database() AND d.datname=$3""",
        identity.metadata_schema,
        identity.db_role,
        expected_database,
    )
    if (
        row is None
        or row["isolation"] != "repeatable read"
        or any(
            row[key] is not False
            for key in ("rolsuper", "rolbypassrls", "rolcreatedb", "rolcreaterole")
        )
    ):
        raise LakeInventoryInvalid()
    database_oid, schema_oid, owner_oid = (
        _oid(row[key]) for key in ("database_oid", "schema_oid", "owner_oid")
    )
    rows = await tx.fetch(
        """SELECT c.oid::bigint AS relation_oid,c.relname AS relation,
                  c.relkind::text AS relkind,c.relowner::bigint AS relation_owner,
                  a.attname AS column,a.atttypid::bigint AS type_oid,
                  a.attnum::int AS ordinal,NOT a.attnotnull AS nullable
             FROM pg_catalog.pg_class c
             LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid
                  AND a.attnum>0 AND NOT a.attisdropped
            WHERE c.relnamespace=$1::bigint::oid AND c.relkind IN ('r','p','v','m','f')
            ORDER BY c.oid,a.attnum LIMIT 8193""",
        schema_oid,
    )
    if not 1 <= len(rows) <= _MAX_COLUMNS:
        raise LakeInventoryInvalid()
    columns = []
    seen: set[tuple[int, int]] = set()
    for item in rows:
        # Unknown relation types are not treated as native metadata tables.
        if item["relkind"] != "r" or item["relation_owner"] != owner_oid:
            raise LakeInventoryInvalid()
        oid, type_oid = _oid(item["relation_oid"]), _oid(item["type_oid"])
        ordinal = item["ordinal"]
        if type(ordinal) is not int or not 1 <= ordinal <= 1600:
            raise LakeInventoryInvalid()
        relation, column, nullable = item["relation"], item["column"], item["nullable"]
        if (
            type(relation) is not str
            or not relation
            or len(relation) > 63
            or type(column) is not str
            or not column
            or len(column) > 63
            or type(nullable) is not bool
            or (oid, ordinal) in seen
        ):
            raise LakeInventoryInvalid()
        seen.add((oid, ordinal))
        columns.append(CatalogColumn(oid, relation, column, type_oid, ordinal, nullable))
    return CatalogShape(database_oid, schema_oid, owner_oid, tuple(columns))


def _oid(value: object) -> int:
    if type(value) is not int or not 1 <= value <= 2**32 - 1:
        raise LakeInventoryInvalid()
    return value


@dataclass(frozen=True)
class FileReference:
    """Canonical private reference, NOT proof of native retention or ownership."""

    tenant: UUID
    path: str = field(repr=False)
    size: int

    def __post_init__(self) -> None:
        # Reuse the established strict path/size/tenant validation.
        LakeFile(self.tenant, self.path, self.size, "0" * 64)


def _stamp(st: os.stat_result) -> tuple[int, ...]:
    return (
        st.st_dev,
        st.st_ino,
        st.st_uid,
        st.st_gid,
        st.st_mode,
        st.st_nlink,
        st.st_size,
        st.st_mtime_ns,
        st.st_ctime_ns,
    )


def fingerprint_reference(
    trusted_root_fd: int, ref: FileReference, *, expected_uid: int
) -> LakeFile:
    """Read one bounded stable regular file inside a trusted opened root.

    Every descendant is a no-follow open relative to held directory FDs.
    Detect changes/replacement during the read; this alone cannot prohibit
    future deletion, prove immutable storage policy, or prove backup T.
    This initial atom is bounded to 64 MiB; larger refs are unsupported.
    """
    if type(expected_uid) is not int or expected_uid < 0 or ref.size > _MAX_ATOM_BYTES:
        raise LakeInventoryInvalid()
    dirs: list[tuple[int, int, str, tuple[int, ...]]] = []
    leaf: int | None = None
    root: int | None = None
    try:
        root = os.dup(trusted_root_fd)
        if not stat.S_ISDIR(os.fstat(root).st_mode):
            raise LakeInventoryInvalid()
        parent = root
        parts = ref.path.split("/")
        for component in parts[:-1]:
            fd = os.open(
                component,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=parent,
            )
            st = os.fstat(fd)
            dirs.append((parent, fd, component, _stamp(st)))
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != expected_uid or st.st_mode & 0o022:
                raise LakeInventoryInvalid()
            parent = fd
        leaf = os.open(
            parts[-1],
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
            dir_fd=parent,
        )
        before = os.fstat(leaf)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != expected_uid
            or before.st_nlink != 1
            or before.st_size != ref.size
            or before.st_mode & 0o022
        ):
            raise LakeInventoryInvalid()
        digest = hashlib.sha256()
        remaining = ref.size
        while remaining:
            data = os.read(leaf, min(_CHUNK, remaining))
            if not data:
                raise LakeInventoryInvalid()
            digest.update(data)
            remaining -= len(data)
        if os.read(leaf, 1) or _stamp(os.fstat(leaf)) != _stamp(before):
            raise LakeInventoryInvalid()
        if _stamp(os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)) != _stamp(before):
            raise LakeInventoryInvalid()
        for ancestor, fd, name, witness in reversed(dirs):
            if (
                _stamp(os.fstat(fd)) != witness
                or _stamp(os.stat(name, dir_fd=ancestor, follow_symlinks=False)) != witness
            ):
                raise LakeInventoryInvalid()
        return LakeFile(ref.tenant, ref.path, ref.size, digest.hexdigest())
    except OSError:
        raise LakeInventoryInvalid() from None
    finally:
        if leaf is not None:
            os.close(leaf)
        for _, fd, _, _ in reversed(dirs):
            os.close(fd)
        if root is not None:
            os.close(root)


def retained_reference_inventory_unavailable() -> None:
    """Deliberately fail closed: actual history layout and deletion lock unproved."""
    raise LakeInventoryInvalid()
