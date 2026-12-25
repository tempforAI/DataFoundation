"""Bounded *private* lake backup inventory (08 §12) for a future v2 archive.

This is neither backup nor restore execution. The real producer must export
one PostgreSQL snapshot while deletion/maintenance/key-activation is locked,
verify actual schema/role ownership and DuckLake catalog version, identify
referenced files, and authenticate their bytes. Keep this inventory encrypted:
relative paths can contain partition information. A signed public manifest
may expose counts, epoch and digest only. The existing tier-one backup/restore
is unchanged; do not allow this validator to bootstrap or overwrite a DB.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from uuid import UUID

from datafoundation.store.lake_catalog import LakeCatalogIdentity

_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_COMPONENT = re.compile(r"[A-Za-z0-9_=-][A-Za-z0-9_.=-]{0,254}\Z")
_MAX_TENANTS = 1024
_MAX_FILES = 100_000
_MAX_SIZE = 2**63 - 1
_MAX_PRIVATE_BYTES = 64 * 1024 * 1024


class LakeInventoryInvalid(ValueError):
    def __init__(self) -> None:
        super().__init__("backup_lake_inventory_invalid")


def _uuid(raw: object) -> UUID:
    try:
        if not isinstance(raw, str) or len(raw) != 36:
            raise LakeInventoryInvalid()
        result = UUID(raw)
        if result.int == 0 or str(result) != raw:
            raise LakeInventoryInvalid()
        return result
    except ValueError:
        raise LakeInventoryInvalid() from None


def _number(raw: object, lo: int, hi: int) -> int:
    if type(raw) is not int or not lo <= raw <= hi:
        raise LakeInventoryInvalid()
    return raw


def _digest(raw: object) -> str:
    if not isinstance(raw, str) or not _DIGEST.fullmatch(raw):
        raise LakeInventoryInvalid()
    return raw


def _relative(raw: object, tenant_id: UUID) -> str:
    if not isinstance(raw, str) or not 1 <= len(raw) <= 1024 or not raw.isascii():
        raise LakeInventoryInvalid()
    path = PurePosixPath(raw)
    parts = path.parts
    if (
        path.is_absolute()
        or path.as_posix() != raw
        or len(parts) < 3
        or len(parts) > 16
        or parts[:2] != ("lake", str(tenant_id))
        or any(part in {".", ".."} or not _COMPONENT.fullmatch(part) for part in parts)
    ):
        raise LakeInventoryInvalid()
    return raw


@dataclass(frozen=True)
class LakeFile:
    tenant_id: UUID
    relative_path: str = field(repr=False)
    size: int
    sha256: str = field(repr=False)

    def __post_init__(self) -> None:
        if type(self.tenant_id) is not UUID or self.tenant_id.int == 0:
            raise LakeInventoryInvalid()
        _relative(self.relative_path, self.tenant_id)
        _number(self.size, 1, _MAX_SIZE)
        _digest(self.sha256)


@dataclass(frozen=True)
class CatalogInventory:
    identity: LakeCatalogIdentity = field(repr=False)
    snapshot_id: int
    # Includes active catalogs for active OR suspended tenants. A partially
    # provisioning catalog must stop this backup instead of silently omitting it.
    files: tuple[LakeFile, ...] = field(repr=False)
    encrypted: bool = False

    def __post_init__(self) -> None:
        _number(self.snapshot_id, 0, _MAX_SIZE)
        if type(self.encrypted) is not bool:
            raise LakeInventoryInvalid()
        if len(self.files) > _MAX_FILES or any(
            item.tenant_id != self.identity.tenant_id for item in self.files
        ):
            raise LakeInventoryInvalid()
        if len({item.relative_path for item in self.files}) != len(self.files):
            raise LakeInventoryInvalid()


@dataclass(frozen=True)
class LakeBackupInventory:
    # Verified stable master-key epoch is an external producer/restore gate;
    # the integer here cannot prove rotation or authorize key deletion.
    key_epoch: int
    catalogs: tuple[CatalogInventory, ...] = field(repr=False)

    def __post_init__(self) -> None:
        _number(self.key_epoch, 1, 2**31 - 1)
        if len(self.catalogs) > _MAX_TENANTS or len(
            {row.identity.tenant_id for row in self.catalogs}
        ) != len(self.catalogs):
            raise LakeInventoryInvalid()
        if self.file_count > _MAX_FILES or self.total_bytes > _MAX_SIZE:
            raise LakeInventoryInvalid()

    @property
    def file_count(self) -> int:
        return sum(len(row.files) for row in self.catalogs)

    @property
    def total_bytes(self) -> int:
        return sum(item.size for row in self.catalogs for item in row.files)

    def private_payload_bytes(self) -> bytes:
        """Canonical plaintext for the future authenticated encryption step."""
        return json.dumps(
            {
                "format": 2,
                "key_epoch": self.key_epoch,
                "catalogs": [
                    {
                        "tenant": str(row.identity.tenant_id),
                        "schema": row.identity.metadata_schema,
                        "role": row.identity.db_role,
                        "data_path": row.identity.local_data_path,
                        "ducklake_format": "1.1",
                        "snapshot_id": row.snapshot_id,
                        "encrypted": row.encrypted,
                        "files": [
                            {"path": item.relative_path, "size": item.size, "sha256": item.sha256}
                            for item in sorted(row.files, key=lambda f: f.relative_path)
                        ],
                    }
                    for row in sorted(self.catalogs, key=lambda row: row.identity.tenant_id.hex)
                ],
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("ascii")

    def public_summary(self, *, encrypted_sha256: str) -> dict[str, object]:
        """Only a caller-proven encrypted-byte digest, never a plaintext digest."""
        return {
            "format": 2,
            "key_epoch": self.key_epoch,
            "catalogs": len(self.catalogs),
            "files": self.file_count,
            "bytes": self.total_bytes,
            "inventory_encrypted_sha256": _digest(encrypted_sha256),
        }


def parse_private_inventory(raw: Mapping[str, object]) -> LakeBackupInventory:
    """Decode only after outer signature and inner authenticated decryption."""
    if (
        set(raw) != {"format", "key_epoch", "catalogs"}
        or type(raw.get("format")) is not int
        or raw["format"] != 2
    ):
        raise LakeInventoryInvalid()
    catalogs = raw["catalogs"]
    if type(catalogs) is not list or len(catalogs) > _MAX_TENANTS:
        raise LakeInventoryInvalid()
    rows = []
    count = 0
    for entry in catalogs:
        if type(entry) is not dict or set(entry) != {
            "tenant",
            "schema",
            "role",
            "data_path",
            "ducklake_format",
            "snapshot_id",
            "files",
            "encrypted",
        }:
            raise LakeInventoryInvalid()
        identity = LakeCatalogIdentity(_uuid(entry["tenant"]))
        if (
            entry["schema"] != identity.metadata_schema
            or entry["role"] != identity.db_role
            or entry["data_path"] != identity.local_data_path
            or entry["ducklake_format"] != "1.1"
            or type(entry["files"]) is not list
            or type(entry["encrypted"]) is not bool
        ):
            raise LakeInventoryInvalid()
        count += len(entry["files"])
        if count > _MAX_FILES:
            raise LakeInventoryInvalid()
        files = []
        for item in entry["files"]:
            if type(item) is not dict or set(item) != {"path", "size", "sha256"}:
                raise LakeInventoryInvalid()
            files.append(
                LakeFile(
                    identity.tenant_id,
                    _relative(item["path"], identity.tenant_id),
                    _number(item["size"], 1, _MAX_SIZE),
                    _digest(item["sha256"]),
                )
            )
        rows.append(
            CatalogInventory(
                identity,
                _number(entry["snapshot_id"], 0, _MAX_SIZE),
                tuple(files),
                entry["encrypted"],
            )
        )
    return LakeBackupInventory(_number(raw["key_epoch"], 1, 2**31 - 1), tuple(rows))


def check_copied_files(inventory: LakeBackupInventory, copied: Sequence[LakeFile]) -> int:
    """Require every actual snapshot-referenced file to be byte-identical.

    Later immutable files from the *same known catalog* may be included in a
    copy after T. Report only their count; do not delete them here. A restore
    must independently validate real catalog references and dry-run any orphan
    operation. Unknown tenant paths, duplicates or partial copies fail closed.
    """
    if len(copied) > _MAX_FILES or sum(item.size for item in copied) > _MAX_SIZE:
        raise LakeInventoryInvalid()
    tenants = {row.identity.tenant_id for row in inventory.catalogs}
    actual: dict[str, LakeFile] = {}
    for item in copied:
        if item.tenant_id not in tenants or item.relative_path in actual:
            raise LakeInventoryInvalid()
        actual[item.relative_path] = item
    wanted = {item.relative_path: item for row in inventory.catalogs for item in row.files}
    if any(actual.get(path) != ref for path, ref in wanted.items()):
        raise LakeInventoryInvalid()
    return len(actual) - len(wanted)


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise LakeInventoryInvalid()
        value[key] = item
    return value


def _nonfinite(_: str) -> object:
    raise LakeInventoryInvalid()


def decode_private_inventory(payload: bytes) -> LakeBackupInventory:
    """Decode only authenticated decrypted bytes; reject duplicates/overflow."""
    if type(payload) is not bytes or not 1 <= len(payload) <= _MAX_PRIVATE_BYTES:
        raise LakeInventoryInvalid()
    try:
        raw = json.loads(
            payload.decode("ascii"), object_pairs_hook=_unique_pairs, parse_constant=_nonfinite
        )
        if type(raw) is not dict:
            raise LakeInventoryInvalid()
        return parse_private_inventory(raw)
    except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
        raise LakeInventoryInvalid() from None
