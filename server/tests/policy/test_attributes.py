from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import cast
from uuid import UUID, uuid4

import pytest

from datafoundation.policy.attributes import (
    AttributeDefinition,
    delete_attribute,
    references_attribute,
    save_attribute_definition,
    set_attribute_values,
    validate_definition,
)
from datafoundation.policy.decision import PolicyError
from datafoundation.store import Database, Tx
from datafoundation.store.db import Row
from tests.policy.test_repository import DEP, T, U
from tests.policy.test_service import WriteTx


class AttrTx(WriteTx):
    def __init__(self) -> None:
        super().__init__()
        self.attribute: Row | None = None
        self.values: dict[UUID, object] = {}

    async def fetch(self, sql: str, *args: object) -> list[Row]:
        if "SELECT id FROM df.org_departments" in sql:
            return [dict(id=DEP)]
        return await super().fetch(sql, *args)

    async def fetchrow(self, sql: str, *args: object) -> Row | None:
        if "df.user_attributes" in sql:
            return self.attribute if self.attribute and args[0] == self.attribute["id"] else None
        return await super().fetchrow(sql, *args)

    async def execute(self, sql: str, *args: object) -> str:
        assert self.locked
        if "INSERT INTO df.user_attributes" in sql:
            cols = (
                "id",
                "tenant_id",
                "key",
                "label",
                "value_type",
                "multi",
                "source",
                "dept_map",
                "inherit_down",
                "description",
                "created_by",
            )
            self.attribute = dict(zip(cols, args, strict=True))
        elif "UPDATE df.user_attributes" in sql:
            assert self.attribute and args[0] == self.attribute["id"]
        elif "DELETE FROM df.user_attributes" in sql:
            self.attribute = None
        elif "INSERT INTO df.user_attribute_values" in sql:
            self.values[cast(UUID, args[2])] = args[3]
        elif "DELETE FROM df.user_attribute_values" in sql:
            self.values.pop(cast(UUID, args[1]), None)
        else:
            return await super().execute(sql, *args)
        return "OK"


class AttrDb:
    def __init__(self) -> None:
        self.tx = AttrTx()

    @asynccontextmanager
    async def in_tenant(self, tenant: UUID) -> AsyncIterator[Tx]:
        assert tenant == T
        yield cast(Tx, self.tx)


@pytest.mark.parametrize(
    "d",
    [
        AttributeDefinition("UPPER", "Name", "string", "manual"),
        AttributeDefinition("x", "", "string", "manual"),
        AttributeDefinition("x", "Name", "other", "manual"),
        AttributeDefinition("x", "Name", "string", "other"),
        AttributeDefinition("x", "Name", "number", "dept_code"),
        AttributeDefinition("x", "Name", "string", "manual", dept_map={DEP: ("a",)}),
        AttributeDefinition("x", "Name", "number", "dept_map", dept_map={DEP: ("a",)}),
        AttributeDefinition("x", "Name", "string", "dept_map", dept_map={DEP: ()}),
    ],
)
def test_invalid_definitions(d: AttributeDefinition) -> None:
    with pytest.raises(PolicyError):
        validate_definition(d)


def test_exact_attribute_reference() -> None:
    node = {"not": {"any": [{"value": {"var": "$user.attr.region"}}]}}
    assert references_attribute(node, "region")
    assert not references_attribute(node, "reg")
    assert not references_attribute({"value": "$user.attr.region"}, "region")


@pytest.mark.asyncio
async def test_attribute_workflow() -> None:
    mock = AttrDb()
    db = cast(Database, mock)
    d = AttributeDefinition("region", "Region", "string", "manual")
    aid = await save_attribute_definition(db, T, U, d)
    assert mock.tx.attribute and mock.tx.attribute["key"] == "region"
    assert (
        await save_attribute_definition(db, T, U, replace(d, label="Area"), attribute_id=aid) == aid
    )
    with pytest.raises(PolicyError):
        await save_attribute_definition(db, T, U, replace(d, key="changed"), attribute_id=aid)
    with pytest.raises(PolicyError):
        await save_attribute_definition(db, T, U, replace(d, value_type="number"), attribute_id=aid)
    target = uuid4()
    assert await set_attribute_values(db, T, U, aid, {target: ("east",)}) == 6
    assert mock.tx.values[target] == '["east"]'
    with pytest.raises(PolicyError):
        await set_attribute_values(db, T, U, aid, {target: ()})
    with pytest.raises(PolicyError):
        await set_attribute_values(db, T, U, aid, {})
    mock.tx.exists = False
    with pytest.raises(PolicyError):
        await set_attribute_values(db, T, U, aid, {target: ("north",)})
    mock.tx.exists = True
    await set_attribute_values(db, T, U, aid, {target: None})
    assert target not in mock.tx.values
    await delete_attribute(db, T, U, aid)
    assert mock.tx.attribute is None
    with pytest.raises(PolicyError):
        await delete_attribute(db, T, U, aid)
    with pytest.raises(PolicyError):
        await save_attribute_definition(
            db,
            T,
            U,
            AttributeDefinition(
                "mapped", "Mapped", "string", "dept_map", dept_map={uuid4(): ("x",)}
            ),
        )
    mid = await save_attribute_definition(
        db,
        T,
        U,
        AttributeDefinition("mapped", "Mapped", "string", "dept_map", dept_map={DEP: ("x",)}),
    )
    with pytest.raises(PolicyError):
        await set_attribute_values(db, T, U, mid, {target: ("east",)})
    assert mock.tx.audit == [
        "attribute.create",
        "attribute.update",
        "attribute.values_update",
        "attribute.values_update",
        "attribute.delete",
        "attribute.create",
    ]
