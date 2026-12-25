"""Read-only, internal tenant lake catalog metadata (P2-01 A).

This primitive does not open a lake, create a role/schema, unseal a password,
change a tenant, initialize files, or register a runtime capability. The caller
must supply a trusted, already-authorized tenant identity (not a request value).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from datafoundation.store.db import Database

CatalogErrorCode = Literal["missing", "inactive", "invalid", "storage_unsupported"]


class LakeCatalogUnavailable(Exception):
    """Fixed, non-secret failure category; never echo catalog contents."""

    def __init__(self, code: CatalogErrorCode) -> None:
        self.code = code
        super().__init__("lake_catalog_" + code)


@dataclass(frozen=True)
class LakeCatalogIdentity:
    """Identifiers and catalog path derived exclusively from a canonical UUID."""

    tenant_id: UUID

    def __post_init__(self) -> None:
        if not isinstance(self.tenant_id, UUID):
            raise LakeCatalogUnavailable("invalid")

    @property
    def metadata_schema(self) -> str:
        return "lake_" + self.tenant_id.hex

    @property
    def db_role(self) -> str:
        return "df_lake_" + self.tenant_id.hex

    @property
    def local_data_path(self) -> str:
        # Deployment root is fixed by 08 §4.3. Filesystem validation belongs
        # to the later native attach primitive, never to a stored path string.
        return f"/data/lake/{self.tenant_id}/"


@dataclass(frozen=True)
class LocalLakeCatalog:
    """Validated current metadata; not a proof of native attachment or ownership."""

    identity: LakeCatalogIdentity = field(repr=False)
    encrypted: bool
    expire_older_than: timedelta
    delete_older_than: timedelta
    data_inlining_row_limit: int
    parquet_compression: Literal["zstd", "snappy"]
    provisioned_at: datetime
    ducklake_format: Literal["1.1"] = "1.1"


def _validate(identity: LakeCatalogIdentity, row: Mapping[str, object]) -> LocalLakeCatalog:
    tenant = row.get("tenant_id")
    if not isinstance(tenant, UUID) or tenant != identity.tenant_id:
        raise LakeCatalogUnavailable("invalid")
    if (
        row.get("tenant_status") != "active"
        or row.get("lake_enabled") is not True
        or row.get("status") != "active"
    ):
        raise LakeCatalogUnavailable("inactive")
    storage = row.get("storage")
    if storage == "s3":
        # R-02 and independent object-store credentials/prefix isolation
        # have not been accepted. Never silently use a local substitute.
        raise LakeCatalogUnavailable("storage_unsupported")
    if (
        storage != "local"
        or row.get("metadata_schema") != identity.metadata_schema
        or row.get("db_role") != identity.db_role
        or row.get("data_path") != identity.local_data_path
        or row.get("ducklake_format") != "1.1"
        or row.get("fixed_durations") is not True
    ):
        raise LakeCatalogUnavailable("invalid")

    encrypted = row.get("encrypted")
    expire = row.get("expire_older_than")
    delete = row.get("delete_older_than")
    inlining = row.get("data_inlining_row_limit")
    compression = row.get("parquet_compression")
    provisioned = row.get("provisioned_at")
    if (
        type(encrypted) is not bool
        or not isinstance(expire, timedelta)
        or not timedelta(days=1) <= expire <= timedelta(days=90)
        or not isinstance(delete, timedelta)
        or delete < timedelta(hours=1)
        or type(inlining) is not int
        or not 0 <= inlining <= 100_000
        or not isinstance(provisioned, datetime)
        or provisioned.utcoffset() is None
    ):
        raise LakeCatalogUnavailable("invalid")

    codec: Literal["zstd", "snappy"]
    if compression == "zstd":
        codec = "zstd"
    elif compression == "snappy":
        codec = "snappy"
    else:
        raise LakeCatalogUnavailable("invalid")

    return LocalLakeCatalog(identity, encrypted, expire, delete, inlining, codec, provisioned)


async def read_local_lake_catalog(db: Database, tenant_id: UUID) -> LocalLakeCatalog:
    """Read under actual tenant RLS, validating only local, enabled, active metadata.

    Missing or inactive means unavailable, never permission to auto-provision.
    This reads no sealed secrets; PostgreSQL errors retain the store's existing
    failure classification. The catalog must be revalidated immediately before
    any later native use; this is not an authorization capability.
    """
    identity = LakeCatalogIdentity(tenant_id)
    async with db.in_tenant(tenant_id) as tx:
        row = await tx.fetchrow(
            """SELECT l.tenant_id,l.metadata_schema,l.db_role,l.data_path,l.storage,
                      l.encrypted,l.status,l.ducklake_format,l.expire_older_than,
                      l.delete_older_than,l.data_inlining_row_limit,l.parquet_compression,
                      l.provisioned_at,t.status AS tenant_status,t.lake_enabled,
                      (EXTRACT(YEAR FROM l.expire_older_than)=0
                       AND EXTRACT(MONTH FROM l.expire_older_than)=0
                       AND EXTRACT(YEAR FROM l.delete_older_than)=0
                       AND EXTRACT(MONTH FROM l.delete_older_than)=0) AS fixed_durations
               FROM df.tenant_lake_catalogs l JOIN df.tenants t ON t.id=l.tenant_id
               WHERE l.tenant_id=$1""",
            tenant_id,
        )
        if row is None:
            raise LakeCatalogUnavailable("missing")
        # asyncpg maps intervals to timedelta: calendar months can be rounded
        # into 30-day durations. Reject such interval values before trusting them.
        return _validate(identity, row)
