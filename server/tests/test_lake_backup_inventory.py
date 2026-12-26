"""Private inventory shape and byte-reference controls, no restore operation."""

import json
from dataclasses import replace
from uuid import UUID

import pytest

from datafoundation.store.lake_backup_inventory import (
    CatalogInventory,
    LakeBackupInventory,
    LakeFile,
    LakeInventoryInvalid,
    check_copied_files,
    decode_private_inventory,
    parse_private_inventory,
)
from datafoundation.store.lake_catalog import LakeCatalogIdentity

A, B = UUID(int=1), UUID(int=2)


def file(t: UUID, name: str, size: int = 12) -> LakeFile:
    return LakeFile(t, f"lake/{t}/raw/{name}", size, "a" * 64)


def test_exact_private_payload_public_summary_and_later_file_count() -> None:
    a, b = file(A, "a.parquet"), file(B, "b.parquet", 20)
    inventory = LakeBackupInventory(
        1,
        (
            CatalogInventory(LakeCatalogIdentity(A), 3, (a,)),
            CatalogInventory(LakeCatalogIdentity(B), 4, (b,)),
        ),
    )
    raw = inventory.private_payload_bytes()
    assert parse_private_inventory(json.loads(raw)) == inventory
    assert decode_private_inventory(raw) == inventory
    with pytest.raises(LakeInventoryInvalid):
        decode_private_inventory(raw.replace(b'"format":2', b'"format":2,"format":2'))
    summary = inventory.public_summary(encrypted_sha256="c" * 64)
    assert summary["files"] == 2 and summary["bytes"] == 32
    assert str(A) not in json.dumps(summary) and "a.parquet" not in json.dumps(summary)
    assert check_copied_files(inventory, [b, file(A, "later.parquet"), a]) == 1
    for copied in (
        [a],
        [a, replace(b, size=21)],
        [a, replace(b, sha256="b" * 64)],
        [a, b, a],
        [a, b, file(UUID(int=9), "other.parquet")],
    ):
        with pytest.raises(LakeInventoryInvalid):
            check_copied_files(inventory, copied)


@pytest.mark.parametrize(
    "path",
    [
        "/lake/a",
        "../lake/a",
        f"lake/{A}/../raw/a",
        f"lake/{B}/raw/a",
        f"lake/{A}//raw/a",
        f"lake/{A}/raw/a\\b",
        f"lake/{A}/raw/a\x00",
    ],
)
def test_refuse_unsafe_or_wrong_tenant_path(path: str) -> None:
    with pytest.raises(LakeInventoryInvalid):
        LakeFile(A, path, 1, "a" * 64)


def test_metadata_cannot_rebind_role_schema_or_root() -> None:
    inv = LakeBackupInventory(
        1, (CatalogInventory(LakeCatalogIdentity(A), 1, (file(A, "x.parquet"),)),)
    )
    for key, value in [
        ("role", "df_owner"),
        ("schema", "df"),
        ("data_path", "/data/lake/"),
        ("ducklake_format", "1.0"),
        ("snapshot_id", True),
        ("encrypted", 0),
    ]:
        raw = json.loads(inv.private_payload_bytes())
        raw["catalogs"][0][key] = value
        with pytest.raises(LakeInventoryInvalid):
            parse_private_inventory(raw)
    with pytest.raises(LakeInventoryInvalid):
        CatalogInventory(LakeCatalogIdentity(A), 3, (file(B, "wrong.parquet"),))
