"""Phase-two metadata primitive only: no DDL, credentials, filesystem or engine."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from datafoundation.store.db import Database
from datafoundation.store.lake_catalog import LakeCatalogIdentity, LakeCatalogUnavailable, _validate

_TENANT = UUID("01ab23cd-4567-489a-bcde-0123456789ab")


def good() -> dict[str, object]:
    ident = LakeCatalogIdentity(_TENANT)
    return {
        "tenant_id": _TENANT,
        "metadata_schema": ident.metadata_schema,
        "db_role": ident.db_role,
        "data_path": ident.local_data_path,
        "storage": "local",
        "encrypted": False,
        "status": "active",
        "tenant_status": "active",
        "lake_enabled": True,
        "ducklake_format": "1.1",
        "expire_older_than": timedelta(days=7),
        "delete_older_than": timedelta(days=1),
        "data_inlining_row_limit": 10,
        "parquet_compression": "zstd",
        "provisioned_at": datetime(2026, 12, 25, tzinfo=UTC),
        "fixed_durations": True,
    }


def test_lake_identity_is_canonical_fixed_and_not_a_sql_or_path_input() -> None:
    ident = LakeCatalogIdentity(_TENANT)
    assert ident.metadata_schema == "lake_01ab23cd4567489abcde0123456789ab"
    assert ident.db_role == "df_lake_01ab23cd4567489abcde0123456789ab"
    assert ident.local_data_path == "/data/lake/01ab23cd-4567-489a-bcde-0123456789ab/"
    for invalid in (str(_TENANT), "../other", "\x00", 123, None):
        with pytest.raises(LakeCatalogUnavailable, match="^lake_catalog_invalid$"):
            LakeCatalogIdentity(cast(UUID, invalid))
    catalog = _validate(ident, good())
    assert catalog.identity == ident and catalog.ducklake_format == "1.1"
    assert catalog.expire_older_than == timedelta(days=7)
    assert catalog.delete_older_than == timedelta(days=1)
    assert catalog.data_inlining_row_limit == 10 and catalog.parquet_compression == "zstd"


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("tenant_id", uuid4(), "invalid"),
        ("tenant_id", str(_TENANT), "invalid"),
        ("tenant_status", "suspended", "inactive"),
        ("lake_enabled", False, "inactive"),
        ("lake_enabled", 1, "inactive"),
        ("status", "provisioning", "inactive"),
        ("status", "disabled", "inactive"),
        ("storage", "s3", "storage_unsupported"),
        ("storage", "unknown", "invalid"),
        ("metadata_schema", "lake_other", "invalid"),
        ("db_role", "df_app", "invalid"),
        ("data_path", "/data/lake/../other/", "invalid"),
        ("data_path", "/data/lake/" + str(_TENANT), "invalid"),
        ("data_path", "s3://bucket/" + str(_TENANT) + "/" + str(uuid4()) + "/", "invalid"),
        ("ducklake_format", "1.0", "invalid"),
        ("fixed_durations", False, "invalid"),
        ("encrypted", 1, "invalid"),
        ("expire_older_than", timedelta(hours=23), "invalid"),
        ("expire_older_than", timedelta(days=91), "invalid"),
        ("delete_older_than", timedelta(minutes=59), "invalid"),
        ("data_inlining_row_limit", True, "invalid"),
        ("data_inlining_row_limit", -1, "invalid"),
        ("data_inlining_row_limit", 100001, "invalid"),
        ("parquet_compression", "other", "invalid"),
        ("provisioned_at", None, "invalid"),
        ("provisioned_at", datetime(2026, 12, 25), "invalid"),
    ],
)
def test_catalog_never_trusts_partial_unbound_or_unsupported_row(
    field: str, value: Any, code: str
) -> None:
    with pytest.raises(LakeCatalogUnavailable, match="^lake_catalog_" + code + "$"):
        _validate(LakeCatalogIdentity(_TENANT), good() | {field: value})


def test_catalog_exact_config_bounds_and_encrypted_local() -> None:
    ident = LakeCatalogIdentity(_TENANT)
    row = good() | {
        "encrypted": True,
        "expire_older_than": timedelta(days=90),
        "delete_older_than": timedelta(hours=1),
        "data_inlining_row_limit": 100000,
        "parquet_compression": "snappy",
    }
    result = _validate(ident, row)
    assert result.encrypted and result.parquet_compression == "snappy"
    assert result.data_inlining_row_limit == 100000


@pytest.mark.asyncio
async def test_bad_identity_is_rejected_before_opening_any_transaction() -> None:
    from datafoundation.store.lake_catalog import read_local_lake_catalog

    class Forbidden:
        def in_tenant(self, _: UUID) -> None:
            pytest.fail("invalid identity unexpectedly reached the database")

    with pytest.raises(LakeCatalogUnavailable, match="^lake_catalog_invalid$"):
        await read_local_lake_catalog(cast(Database, Forbidden()), cast(UUID, "invalid"))
