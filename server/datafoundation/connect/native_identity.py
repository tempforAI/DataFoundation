"""Dedicated internal PostgreSQL physical identity; never an API response field.

A current registration can bind only actual cluster/system, database and
relation OIDs from a successful complete discovery of its configuration.
Unverified/legacy identity remains None; no fake IDs or inferred backfill.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, cast

_U64 = re.compile(r"^[1-9][0-9]{0,19}$")
MAX_OID = 4_294_967_295
MAX_VERSION = 2_147_483_647
MAX_SYSTEM = 18_446_744_073_709_551_615
_KEYS = frozenset({"driver", "system_identifier", "database_oid", "relation_oid", "config_version"})

# pg_control_system returns signed bigint; normalize its bit representation to
# an unsigned decimal string, including a cluster identifier with the high bit.
DB_IDENTITY_SQL = """
SELECT CASE WHEN c.system_identifier<0
       THEN (c.system_identifier::numeric+18446744073709551616)::text
       ELSE c.system_identifier::text END AS system_identifier,
       d.oid::bigint AS database_oid
FROM pg_catalog.pg_control_system() c
JOIN pg_catalog.pg_database d ON d.datname=current_database()
"""


def _uint(value: object, maximum: int) -> bool:
    return type(value) is int and 1 <= value <= maximum


@dataclass(frozen=True, repr=False)
class DatabaseIdentity:
    system_identifier: str
    database_oid: int

    @classmethod
    def parse(cls, system: object, oid: object) -> DatabaseIdentity | None:
        if (
            not isinstance(system, str)
            or not _U64.fullmatch(system)
            or int(system) > MAX_SYSTEM
            or not _uint(oid, MAX_OID)
        ):
            return None
        return cls(system, cast(int, oid))


@dataclass(frozen=True, repr=False)
class RelationIdentity:
    database: DatabaseIdentity
    relation_oid: int

    @classmethod
    def parse(cls, database: DatabaseIdentity | None, oid: object) -> RelationIdentity | None:
        if database is None or not _uint(oid, MAX_OID):
            return None
        return cls(database, cast(int, oid))

    def bind(self, version: int) -> BoundIdentity:
        if not _uint(version, MAX_VERSION):
            raise ValueError("invalid source generation")
        return BoundIdentity(self, version)


@dataclass(frozen=True, repr=False)
class BoundIdentity:
    relation: RelationIdentity
    config_version: int

    def json(self) -> dict[str, str | int]:
        return {
            "driver": "postgresql",
            "system_identifier": self.relation.database.system_identifier,
            "database_oid": self.relation.database.database_oid,
            "relation_oid": self.relation.relation_oid,
            "config_version": self.config_version,
        }


def parse_bound(raw: object, version: int | None = None) -> BoundIdentity | None:
    try:
        raw = json.loads(raw) if isinstance(raw, str) else raw
        if (
            not isinstance(raw, dict)
            or set(raw) != _KEYS
            or raw["driver"] != "postgresql"
            or not _uint(raw["config_version"], MAX_VERSION)
            or (version is not None and raw["config_version"] != version)
        ):
            return None
        db = DatabaseIdentity.parse(raw["system_identifier"], raw["database_oid"])
        relation = RelationIdentity.parse(db, raw["relation_oid"])
        return relation.bind(raw["config_version"]) if relation is not None else None
    except (ValueError, TypeError):
        return None


async def read_database_identity(conn: Any) -> DatabaseIdentity | None:
    """Use a nested savepoint so an explicitly revoked function does not
    abort the outer read-only discovery transaction. No extra source grants.
    """
    try:
        async with conn.transaction():
            row = await conn.fetchrow(DB_IDENTITY_SQL)
            if row is None:
                return None
            return DatabaseIdentity.parse(row["system_identifier"], row["database_oid"])
    except Exception:
        # Permission, unsupported identity or other uncertainty: no identity
        # proof. Existing metadata-only discovery may proceed, but no binding.
        return None
