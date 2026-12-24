from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import cast
from uuid import UUID, uuid4

import pytest

from datafoundation.policy.decision import Grant, PolicyError
from datafoundation.policy.meta import MetaDenied
from datafoundation.policy.service import (
    PolicyConflict,
    delete_grant,
    save_grant,
    set_role_features,
)
from datafoundation.store import Database, Tx
from datafoundation.store.db import Row
from tests.policy.test_repository import DS, FakeTx, T, U


class WriteTx(FakeTx):
    def __init__(self) -> None:
        super().__init__()
        self.member = dict(identity="owner", status="active", department_id=None)
        self.version = 3
        self.grant: dict[str, object] | None = None
        self.audit: list[str] = []
        self.locked = False
        self.features = frozenset({"df.policy.manage"})
        self.exists = True

    async def fetch(self, sql: str, *args: object) -> list[Row]:
        if "df.feature_grants" in sql:
            return [dict(role_key="sales", features=self.features)]
        if "df.grants" in sql:
            return [self.grant] if self.grant else []
        return await super().fetch(sql, *args)

    async def fetchrow(self, sql: str, *args: object) -> Row | None:
        if "df.grants" in sql:
            return self.grant if self.grant and self.grant["id"] == args[0] else None
        return await super().fetchrow(sql, *args)

    async def fetchval(self, sql: str, *args: object) -> object:
        if "FROM df.tenants" in sql and "FOR UPDATE" in sql:
            self.locked = args == (T,)
            return T if self.locked else None
        assert self.locked
        if "FROM df.semantic_releases" in sql:
            return False
        if "FROM df.zens_ontology_cache" in sql:
            return None
        if "SELECT EXISTS" in sql:
            return self.exists
        if "INSERT INTO df.grants" in sql or "UPDATE df.grants" in sql:
            assert args[1] == T and args[14] == U
            columns = (
                "id",
                "tenant_id",
                "subject_type",
                "subject_ref",
                "resource_type",
                "resource_ref",
                "actions",
                "row_filter",
                "column_default",
                "column_rules",
                "channels",
                "valid_from",
                "valid_until",
                "note",
                "updated_by",
            )
            version = 1 if self.grant is None else int(str(self.grant["version"])) + 1
            self.grant = dict(zip(columns, args[:15], strict=True), version=version)
            return version
        if "UPDATE df.tenants" in sql:
            self.version += 1
            return self.version
        if "INSERT INTO df.audit_log" in sql:
            self.audit.append(str(args[4]))
            return uuid4()
        if "SELECT features" in sql:
            return list(self.features)
        raise AssertionError(sql)

    async def execute(self, sql: str, *args: object) -> str:
        assert self.locked
        if "DELETE FROM df.grants" in sql:
            assert self.grant and args == (self.grant["id"], self.grant["version"])
            self.grant = None
        elif "INSERT INTO df.feature_grants" in sql:
            assert args[0] == T and args[3] == U
        else:
            raise AssertionError
        return "OK"


class WriteDb:
    def __init__(self) -> None:
        self.tx = WriteTx()

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Tx]:
        assert tenant == T
        yield cast(Tx, self.tx)


G = Grant(T, uuid4(), "everyone", None, "dataset", str(DS), frozenset({"query"}))


@pytest.mark.asyncio
async def test_grant_workflow_and_audit() -> None:
    mock = WriteDb()
    db = cast(Database, mock)
    first = await save_grant(db, T, U, G)
    assert first.id != G.id and first.version == 1 and first.policy_version == 4
    second = await save_grant(db, T, U, replace(G, id=first.id), expected_version=1)
    assert second.version == 2 and second.policy_version == 5
    with pytest.raises(PolicyConflict):
        await save_grant(db, T, U, replace(G, id=first.id), expected_version=1)
    with pytest.raises(PolicyConflict):
        await delete_grant(db, T, U, first.id, 1)
    assert await delete_grant(db, T, U, first.id, 2) == 6
    assert mock.tx.audit == ["grant.create", "grant.update", "grant.delete"]
    assert mock.tx.grant is None
    assert await set_role_features(db, T, U, "sales", frozenset({"df.catalog.view"})) == 7
    assert mock.tx.audit[-1] == "feature_grant.update"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subject", "resource"),
    [
        ("role", "source"),
        ("member", "dashboard"),
        ("department", "data_api"),
        ("department_tree", "action"),
        ("app", "space"),
        ("everyone", "all"),
    ],
)
async def test_registered_scope(subject: str, resource: str) -> None:
    mock = WriteDb()
    db = cast(Database, mock)
    ref = None if subject == "everyone" else ("sales" if subject == "role" else str(U))
    target = None if resource == "all" else ("source" if resource == "space" else str(DS))
    g = replace(
        G,
        subject_type=subject,
        subject_ref=ref,
        resource_type=resource,
        resource_ref=target,
        actions=frozenset({"discover"}),
    )
    assert (await save_grant(db, T, U, g)).version == 1


@pytest.mark.asyncio
async def test_denied_mutations() -> None:
    mock = WriteDb()
    db = cast(Database, mock)
    for g in (
        replace(G, tenant_id=uuid4()),
        replace(G, subject_type="member", subject_ref="bad"),
        replace(G, resource_type="metric", resource_ref="metric"),
        replace(G, resource_type="source", resource_ref="bad", actions=frozenset({"discover"})),
    ):
        with pytest.raises(PolicyError):
            await save_grant(db, T, U, g)
    mock.tx.exists = False
    with pytest.raises(PolicyError):
        await save_grant(db, T, U, replace(G, subject_type="role", subject_ref="unknown"))
    with pytest.raises(PolicyError):
        await set_role_features(db, T, U, "unknown", frozenset())
    with pytest.raises(PolicyError):
        await set_role_features(db, T, U, "owner", frozenset())
    mock.tx.exists = True
    mock.tx.member = dict(identity="member", status="active", department_id=None)
    with pytest.raises(MetaDenied, match="self_grant_forbidden"):
        await set_role_features(db, T, U, "sales", frozenset())
    with pytest.raises(MetaDenied, match="grant_exceeds_own"):
        await set_role_features(db, T, U, "other", frozenset({"df.catalog.view"}))
    mock.tx.features = frozenset()
    with pytest.raises(MetaDenied, match="permission_denied"):
        await save_grant(db, T, U, G)
    assert mock.tx.audit == []
