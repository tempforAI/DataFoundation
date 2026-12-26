import json
from datetime import UTC, datetime
from typing import cast
from uuid import uuid4

import pytest

from datafoundation.policy.decision import ColumnRule, PolicyError, decide
from datafoundation.policy.repository import _ancestors, _attribute, _rules, load_snapshot_tx
from datafoundation.store.db import Row, Tx

T, U, DEP, PARENT, DS, COL = [uuid4() for _ in range(6)]


class FakeTx:
    """Deterministic store boundary fixture; the live test independently checks RLS."""

    def __init__(self) -> None:
        self.tenant: Row | None = dict(
            policy_version=3, org_authz_version=2, status="active", fresh=True
        )
        self.snapshot: Row | None = dict(authz_version=2, timezone="UTC", fresh=True)
        self.member: Row | None = dict(identity="member", status="active", department_id=DEP)

    async def fetchrow(self, sql: str, *args: object) -> Row | None:
        if "df.tenants" in sql:
            return self.tenant if args and args[0] == T else None
        if "df.org_snapshots" in sql:
            return self.snapshot
        if "df.org_members" in sql:
            return self.member if args == (U,) else None
        raise AssertionError

    async def fetch(self, sql: str, *args: object) -> list[Row]:
        if "df.org_departments" in sql:
            return [
                dict(id=DEP, parent_id=PARENT, code="d"),
                dict(id=PARENT, parent_id=None, code="p"),
            ]
        if "df.org_member_roles" in sql:
            return [dict(role_key="sales")]
        if "df.user_attributes" in sql:
            return [
                dict(
                    key="code",
                    value_type="string",
                    source="dept_code",
                    dept_map=None,
                    inherit_down=True,
                    multi=False,
                    value_list=None,
                ),
                dict(
                    key="mapped",
                    value_type="number",
                    source="dept_map",
                    dept_map={str(PARENT): [12, 13]},
                    inherit_down=True,
                    multi=True,
                    value_list=None,
                ),
                dict(
                    key="flag",
                    value_type="boolean",
                    source="manual",
                    dept_map=None,
                    inherit_down=False,
                    multi=False,
                    value_list="[true]",
                ),
            ]
        if "df.grants" in sql:
            return [
                dict(
                    id=U,
                    subject_type="everyone",
                    subject_ref=None,
                    resource_type="dataset",
                    resource_ref=str(DS),
                    actions=["query"],
                    row_filter=None,
                    column_default="by_sensitivity",
                    column_rules=None,
                    channels=None,
                    valid_from=None,
                    valid_until=None,
                )
            ]
        if "df.datasets" in sql:
            return [
                dict(
                    id=DS,
                    space="raw",
                    name="items",
                    kind="lake",
                    origin="upload",
                    native_physical=None,
                    last_snapshot_id=None,
                )
            ]
        if "df.dataset_columns" in sql:
            return [
                dict(
                    id=COL,
                    dataset_id=DS,
                    name="region",
                    source_column="",
                    engine_type="VARCHAR",
                    sensitivity="public",
                    mask_fn=None,
                    is_system=False,
                    removed_at=None,
                )
            ]
        raise AssertionError


@pytest.mark.asyncio
async def test_snapshot() -> None:
    fake = FakeTx()
    snap = await load_snapshot_tx(cast(Tx, fake), T, U, "web")
    assert snap.principal.attrs == {"code": "d", "mapped": (12, 13), "flag": True}
    assert snap.datasets[0].columns[0].id == COL
    assert snap.grants[0].tenant_id == T
    assert snap.principal.policy_version == 3
    assert snap.principal.department_ancestors == {DEP, PARENT}
    with pytest.raises(PolicyError):
        await load_snapshot_tx(cast(Tx, fake), uuid4(), U, "web")
    with pytest.raises(PolicyError):
        await load_snapshot_tx(cast(Tx, fake), T, U, "open_api")
    with pytest.raises(PolicyError):
        await load_snapshot_tx(cast(Tx, fake), T, uuid4(), "web")
    fake.snapshot = None
    with pytest.raises(PolicyError):
        await load_snapshot_tx(cast(Tx, fake), T, U, "web")


def test_stored_inputs() -> None:
    assert _rules('{"a":"visible"}') == {"a": "visible"}
    for bad_rule in ("[]", '{"a":"wrong"}'):
        with pytest.raises(PolicyError):
            _rules(bad_rule)
    assert _attribute(None, "string", False) is None
    assert _attribute(["2026-12-24"], "date", False) == "2026-12-24"
    for bad, kind in [
        (["yesterday"], "date"),
        ([float("inf")], "number"),
        ([1, 2], "number"),
        ([True], "number"),
        ("{}", "string"),
    ]:
        with pytest.raises(PolicyError):
            _attribute(bad, kind, False)
    with pytest.raises(PolicyError):
        _ancestors(DEP, {DEP: {"parent_id": DEP}})
    with pytest.raises(PolicyError):
        _ancestors(DEP, {})


@pytest.mark.asyncio
async def test_fixed_native_system_metadata_snapshot_both_scopes() -> None:
    table_uuid = uuid4()
    loaded, run = uuid4(), uuid4()

    class NativeFakeTx(FakeTx):
        async def fetch(self, sql: str, *args: object) -> list[Row]:
            if "df.datasets" in sql:
                assert "native_physical" in sql and "last_snapshot_id" in sql
                return [
                    dict(
                        id=DS,
                        space="raw",
                        name="items",
                        kind="lake",
                        origin="sync",
                        native_physical=json.dumps(
                            {
                                "native_identity": {
                                    "schema_id": 2,
                                    "table_id": 3,
                                    "table_uuid": str(table_uuid),
                                },
                            }
                        ),
                        last_snapshot_id=9,
                    )
                ]
            if "df.dataset_columns" in sql:
                assert "is_system" in sql
                rows = await super().fetch(sql, *args)
                for id_, name, engine in (
                    (loaded, "_df_loaded_at", "TIMESTAMPTZ"),
                    (run, "_df_run_id", "UUID"),
                ):
                    rows.append(
                        dict(
                            id=id_,
                            dataset_id=DS,
                            name=name,
                            source_column="",
                            engine_type=engine,
                            sensitivity="secret",
                            mask_fn=None,
                            semantic_type=None,
                            removed_at=None,
                            is_system=True,
                        )
                    )
                return rows
            return await super().fetch(sql, *args)

    fake = NativeFakeTx()
    fake.member = dict(identity="owner", status="active", department_id=DEP)
    for scope in (None, frozenset({DS})):
        snap = await load_snapshot_tx(cast(Tx, fake), T, U, "web", dataset_ids=scope)
        ds = snap.datasets[0]
        identity = ds.native_system_identity
        assert identity is not None
        assert (identity.tenant, identity.dataset, identity.name) == (T, DS, "items")
        assert (
            identity.schema_id,
            identity.table_id,
            identity.table_uuid,
            identity.snapshot_id,
        ) == (
            2,
            3,
            table_uuid,
            9,
        )
        assert {c.name: c.is_system for c in ds.columns} == {
            "region": False,
            "_df_loaded_at": True,
            "_df_run_id": True,
        }
        decision = decide(
            snap.principal, ds, "query", snap.grants, datetime(2026, 12, 25, tzinfo=UTC)
        )
        assert decision.allowed
        assert decision.cols[COL] == ColumnRule.VISIBLE
        assert decision.cols[loaded] == decision.cols[run] == ColumnRule.HIDDEN
