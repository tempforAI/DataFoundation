"""Strict canonical native identity and unknown evidence fail-closed."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

from datafoundation.connect.discovery import Shape, metadata_diff
from datafoundation.connect.native_identity import (
    DatabaseIdentity,
    RelationIdentity,
    parse_bound,
    read_database_identity,
)


@pytest.mark.security
@pytest.mark.req("06:C-07")
def test_canonical_native_identity_bounds_and_no_repr_values() -> None:
    database = DatabaseIdentity.parse("18446744073709551615", 4294967295)
    assert database is not None
    relation = RelationIdentity.parse(database, 1)
    assert relation is not None
    bound = relation.bind(1)
    assert parse_bound(bound.json(), 1) == bound
    assert "18446744073709551615" not in repr(bound)
    for bad in (
        "",
        "0",
        "-1",
        "01",
        "18446744073709551616",
        1,
    ):
        assert DatabaseIdentity.parse(bad, 1) is None
    for bad_oid in (0, -1, True, 4294967296, "1"):
        assert DatabaseIdentity.parse("1", bad_oid) is None
        assert RelationIdentity.parse(database, bad_oid) is None
    assert RelationIdentity.parse(None, 1) is None
    with pytest.raises(ValueError):
        relation.bind(0)
    value = bound.json()
    for bad_bound in (
        None,
        "bad",
        {},
        dict(value, driver="mysql"),
        dict(value, config_version=True),
        dict(value, relation_oid="1"),
        dict(value, extra=1),
    ):
        assert parse_bound(bad_bound) is None
    assert parse_bound(value, 2) is None


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("06:C-07")
async def test_unknown_database_identity_uses_nested_savepoint() -> None:
    class Connection:
        denied = False

        @asynccontextmanager
        async def transaction(self) -> AsyncIterator[None]:
            yield

        async def fetchrow(self, sql: str) -> dict[str, object] | None:
            assert "pg_catalog.pg_control_system()" in sql
            if self.denied:
                raise RuntimeError("synthetic permission denied")
            return {"system_identifier": "123", "database_oid": 456}

    conn = Connection()
    assert await read_database_identity(conn) == DatabaseIdentity("123", 456)
    conn.denied = True
    assert await read_database_identity(conn) is None


@pytest.mark.security
@pytest.mark.req("06:C-08")
def test_same_shape_identity_change_only_confirmed_complete() -> None:
    db = DatabaseIdentity("123", 456)
    one = RelationIdentity(db, 1).bind(1)
    two = RelationIdentity(db, 2).bind(1)
    previous = {("public", "orders"): Shape((("id", "integer"),), ("id",), one)}
    current = {("public", "orders"): Shape((("id", "integer"),), ("id",), two)}
    assert metadata_diff(previous, current, partial=False)["columns_changed"][0][
        "native_identity_changed"
    ]
    assert not metadata_diff(previous, current, partial=True)["columns_changed"]
    unknown = {("public", "orders"): Shape((("id", "integer"),), ("id",), None)}
    assert not metadata_diff(unknown, current, partial=False)["columns_changed"]
