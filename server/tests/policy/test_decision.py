from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TypedDict, Unpack
from uuid import UUID, uuid4

import duckdb
import pytest
from sqlglot import exp

from datafoundation.policy.decision import (
    ColumnRule,
    ColumnSpec,
    DatasetSpec,
    Grant,
    PolicyError,
    PolicyPrincipal,
    VisibleSet,
    decide,
    decide_resource,
)

T, U, D, A, B, C, DEPT, PARENT = [uuid4() for _ in range(8)]
NOW = datetime(2026, 12, 24, tzinfo=UTC)
P = PolicyPrincipal(
    T,
    "member",
    "sql",
    U,
    department_id=DEPT,
    department_tree=frozenset({DEPT}),
    department_ancestors=frozenset({DEPT, PARENT}),
    roles=frozenset({"sales"}),
    attrs={"region": "east"},
)
DS = DatasetSpec(
    T,
    D,
    "raw",
    "items",
    "lake",
    (
        ColumnSpec(A, "region", "region", "VARCHAR", "public"),
        ColumnSpec(B, "amount", "amount", "INTEGER", "masked"),
        ColumnSpec(C, "private", "private", "VARCHAR", "secret", object_property="private"),
    ),
    object_key="item",
)


class GrantChanges(TypedDict, total=False):
    tenant_id: UUID
    id: UUID
    subject_type: str
    subject_ref: str | None
    resource_type: str
    resource_ref: str | None
    actions: frozenset[str]
    row_filter: object
    column_default: str
    column_rules: Mapping[str, str]
    channels: frozenset[str] | None
    valid_from: datetime | None
    valid_until: datetime | None
    dangling: bool


def grant(**changes: Unpack[GrantChanges]) -> Grant:
    return replace(
        Grant(T, uuid4(), "everyone", None, "dataset", str(D), frozenset({"query"})), **changes
    )


def test_merge_and_caps() -> None:
    g = grant(row_filter={"col": str(A), "op": "eq", "value": {"var": "$user.attr.region"}})
    h = grant(
        row_filter={"col": str(B), "op": "gt", "value": 10},
        column_rules={str(B): "visible", str(C): "hidden"},
    )
    result = decide(P, DS, "query", (g, h), NOW)
    assert result.allowed and result.discoverable
    assert result.cols == {A: ColumnRule.VISIBLE, B: ColumnRule.VISIBLE, C: ColumnRule.HIDDEN}
    with duckdb.connect() as db:
        db.execute("create table sample(region varchar, amount int, private varchar)")
        db.execute("insert into sample values ('east',1,'a'),('west',11,'b'),('west',1,'c')")
        assert db.execute(
            exp.select("amount")
            .from_("sample __src")
            .where(result.rows)
            .order_by("amount")
            .sql(dialect="duckdb")
        ).fetchall() == [(1,), (11,)]
    owner = replace(P, account_role="owner", channel="agent")
    assert decide(owner, DS, "query", (), NOW).cols == {
        A: ColumnRule.VISIBLE,
        B: ColumnRule.MASK,
        C: ColumnRule.HIDDEN,
    }
    assert decide(P, DS, "export", (g,), NOW).discoverable
    assert not decide(P, DS, "export", (g,), NOW).allowed


@pytest.mark.parametrize(
    "change",
    [
        {"tenant_id": uuid4()},
        {"subject_type": "app", "subject_ref": str(U)},
        {"subject_type": "role", "subject_ref": "unknown"},
        {"subject_type": "department", "subject_ref": str(PARENT)},
        {"resource_type": "source"},
        {"resource_type": "space", "resource_ref": "dwd"},
        {"channels": frozenset({"web"})},
        {"valid_until": NOW},
        {"dangling": True},
        {"valid_from": NOW + timedelta(seconds=1)},
    ],
)
def test_not_applicable(change: GrantChanges) -> None:
    assert not decide(P, DS, "query", (grant(**change),), NOW).allowed


@pytest.mark.parametrize(
    "change",
    [
        {"subject_type": "role", "subject_ref": "sales"},
        {"subject_type": "member", "subject_ref": str(U)},
        {"subject_type": "department", "subject_ref": str(DEPT)},
        {"subject_type": "department_tree", "subject_ref": str(PARENT)},
        {"resource_type": "space", "resource_ref": "raw"},
        {"resource_type": "all", "resource_ref": None},
        {"valid_from": NOW},
    ],
)
def test_applicable(change: GrantChanges) -> None:
    assert decide(P, DS, "query", (grant(**change),), NOW).allowed


def test_app_and_resource() -> None:
    app = replace(P, kind="app", user_id=None, app_id=U, channel="open_api")
    g = grant(subject_type="app", subject_ref=str(U))
    assert decide(app, DS, "query", (g,), NOW).allowed
    assert not decide(app, DS, "query", (grant(),), NOW).allowed
    assert not decide(replace(P, tenant_id=uuid4()), DS, "query", (grant(),), NOW).allowed
    assert not decide(replace(P, kind="system"), DS, "query", (grant(),), NOW).allowed
    external = replace(P, roles=frozenset({"external"}))
    assert not decide(external, DS, "query", (grant(),), NOW).allowed
    source = grant(resource_type="source", actions=frozenset({"manage"}))
    assert decide_resource(P, "source", str(D), "discover", (source,), NOW)
    assert not decide_resource(P, "source", str(D), "query", (source,), NOW)
    assert not decide_resource(P, "source", str(D), "manage", (grant(),), NOW)
    assert decide_resource(replace(P, account_role="owner"), "source", str(D), "manage", (), NOW)


def test_missing_under_not_and_injection() -> None:
    missing = {"not": {"col": str(A), "op": "eq", "value": {"var": "$user.attr.missing"}}}
    result = decide(P, DS, "query", (grant(row_filter=missing),), NOW)
    assert result.rows.sql().upper() == "FALSE"
    evil = "east' OR 1=1 --"
    result = decide(
        P, DS, "query", (grant(row_filter={"col": str(A), "op": "eq", "value": evil}),), NOW
    )
    with duckdb.connect() as db:
        db.execute("create table sample(region varchar)")
        db.execute("insert into sample values ('east'),('west'),(NULL)")
        assert (
            db.execute(
                exp.select("*").from_("sample __src").where(result.rows).sql(dialect="duckdb")
            ).fetchall()
            == []
        )


@pytest.mark.parametrize(
    "f",
    [
        {"col": str(A), "op": "in", "value": ["east", "west"]},
        {"col": str(A), "op": "not_in", "value": {"var": "$user.roles"}},
        {"col": str(A), "op": "starts_with", "value": "ea"},
        {"col": str(A), "op": "contains", "value": "a"},
        {"col": str(A), "op": "is_null"},
        {"col": str(A), "op": "not_null"},
        {"col": str(B), "op": "between", "value": [1, 5]},
        {
            "all": [
                {"col": str(A), "op": "ne", "value": "east"},
                {"col": str(B), "op": "lte", "value": 10},
            ]
        },
        {
            "any": [
                {"col": str(B), "op": "gte", "value": 1},
                {"col": str(B), "op": "lt", "value": 10},
            ]
        },
    ],
)
def test_filter_operations(f: object) -> None:
    assert decide(P, DS, "query", (grant(row_filter=f),), NOW).rows.sql()


@pytest.mark.parametrize(
    "f",
    [
        {},
        {"not": []},
        {"any": []},
        {"col": "invalid", "op": "eq", "value": 1},
        {"col": str(A), "op": "raw", "value": "a"},
        {"col": str(A), "op": "eq", "value": {"var": "unknown"}},
        {"col": str(B), "op": "eq", "value": "1"},
        {"col": str(A), "op": "eq", "value": None},
        {"col": str(A), "op": "is_null", "value": 1},
        {"col": str(A), "op": "in", "value": []},
        {"col": str(A), "op": "in", "value": "east"},
        {"col": str(B), "op": "contains", "value": 1},
    ],
)
def test_corrupt_policy_fails(f: object) -> None:
    with pytest.raises(PolicyError):
        decide(P, DS, "query", (grant(row_filter=f),), NOW)


def test_inherit_hidden_and_relation() -> None:
    g = grant(
        row_filter={"inherit_object": {"object": "item", "match": "identity", "columns": [str(A)]}},
        column_default="visible",
    )
    with pytest.raises(PolicyError, match="zens_unavailable"):
        decide(P, DS, "query", (g,), NOW)
    v = {("item", "identity"): VisibleSet(False, (("east",),), frozenset({"private"}))}
    result = decide(P, DS, "query", (g,), NOW, visible_sets=v)
    assert result.cols[C] == ColumnRule.HIDDEN
    assert result.relations[0].keys == (("east",),)
    with duckdb.connect() as db:
        db.execute("create table sample(region varchar)")
        db.execute("insert into sample values (' east '),('west'),(NULL)")
        db.execute("create temp table __vis_0(k1 varchar)")
        db.execute("insert into __vis_0 values ('east')")
        assert db.execute(
            exp.select("*").from_("sample __src").where(result.rows).sql(dialect="duckdb")
        ).fetchall() == [(" east ",)]
    assert (
        decide(P, DS, "query", (g,), NOW, visible_sets={("item", "identity"): VisibleSet(True, ())})
        .rows.sql()
        .upper()
        == "TRUE"
    )
    assert (
        decide(
            P, DS, "query", (g,), NOW, visible_sets={("item", "identity"): VisibleSet(False, ())}
        )
        .rows.sql()
        .upper()
        == "FALSE"
    )


def test_hidden_removed_and_grant_corruption() -> None:
    assert not decide(
        P, DS, "query", (grant(column_rules={str(A): "hidden", str(B): "hidden"}),), NOW
    ).allowed
    with pytest.raises(PolicyError):
        decide(P, DS, "query", (grant(column_rules={str(A): "unknown"}),), NOW)
    with pytest.raises(PolicyError):
        decide(
            P,
            DS,
            "query",
            (grant(resource_type="all", resource_ref=None, column_rules={str(A): "hidden"}),),
            NOW,
        )
    removed = replace(DS, columns=(replace(DS.columns[0], removed=True), *DS.columns[1:]))
    assert (
        decide(
            P,
            removed,
            "query",
            (grant(row_filter={"col": str(A), "op": "eq", "value": "east"}),),
            NOW,
        )
        .rows.sql()
        .upper()
        == "FALSE"
    )


@pytest.mark.parametrize(
    ("typ", "op", "value"),
    [
        ("BOOLEAN", "eq", True),
        ("DECIMAL(18,2)", "eq", "12.34"),
        ("DATE", "eq", "2026-12-24"),
        ("TIMESTAMPTZ", "eq", "2026-12-24T00:00:00+08:00"),
        ("DATE", "in_range", {"rel": "today"}),
        ("DATE", "in_range", {"rel": "yesterday"}),
        ("DATE", "in_range", {"rel": "last_n_days:3"}),
        ("DATE", "in_range", {"rel": "last_n_months:12"}),
        ("DATE", "in_range", {"rel": "last_month"}),
        ("DATE", "in_range", {"rel": "this_month"}),
        ("DATE", "in_range", {"from": "2026-01-01", "to": "2026-12-24"}),
        ("TIMESTAMPTZ", "in_range", {"rel": "today"}),
        ("VARCHAR", "in", {"var": "$user.department"}),
    ],
)
def test_typed_filters(typ: str, op: str, value: object) -> None:
    ds = replace(DS, columns=(replace(DS.columns[0], engine_type=typ), *DS.columns[1:]))
    result = decide(
        P, ds, "query", (grant(row_filter={"col": str(A), "op": op, "value": value}),), NOW
    )
    assert result.rows.sql(dialect="duckdb")


@pytest.mark.parametrize(
    ("typ", "op", "value"),
    [
        ("BOOLEAN", "gt", True),
        ("BOOLEAN", "in", [True]),
        ("VARCHAR", "between", ["a", "z"]),
        ("INTEGER", "between", [1]),
        ("INTEGER", "in_range", {"rel": "today"}),
        ("JSON", "eq", "{}"),
        ("DATE", "in_range", "today"),
        ("DATE", "in_range", {"rel": "unknown"}),
        ("DATE", "in_range", {"rel": "last_n_days:0"}),
        ("DATE", "in_range", {"from": "2026-02-01", "to": "2026-01-01"}),
        ("DATE", "eq", "yesterday"),
        ("TIMESTAMP", "eq", "2026-12-24T12:00:00"),
        ("DECIMAL(18,2)", "eq", "NaN"),
        ("INTEGER", "eq", 2.5),
        ("INTEGER", "eq", []),
    ],
)
def test_bad_typed_filters(typ: str, op: str, value: object) -> None:
    ds = replace(DS, columns=(replace(DS.columns[0], engine_type=typ), *DS.columns[1:]))
    with pytest.raises(PolicyError):
        decide(P, ds, "query", (grant(row_filter={"col": str(A), "op": op, "value": value}),), NOW)


def test_fail_closed_corruption_and_inherit_limits() -> None:
    for f in (
        {"col": 123, "op": "eq", "value": "x"},
        {"col": str(A), "op": 0, "value": 1},
        {"col": str(A), "op": "eq"},
        {"col": str(A), "op": "eq", "value": {"var": 5}},
        {"inherit_object": None},
        {"inherit_object": {"object": "x"}},
        {"inherit_object": {"object": "x", "match": "wrong", "columns": []}},
        {"inherit_object": {"object": "x", "match": "record_id", "columns": [str(B)]}},
    ):
        with pytest.raises(PolicyError):
            decide(P, DS, "query", (grant(row_filter=f),), NOW)
    app = replace(P, kind="app", user_id=None, app_id=U, channel="open_api")
    g = grant(
        subject_type="app",
        subject_ref=str(U),
        row_filter={"col": str(A), "op": "eq", "value": {"var": "$user.id"}},
    )
    with pytest.raises(PolicyError):
        decide(app, DS, "query", (g,), NOW)
    g = grant(
        row_filter={"inherit_object": {"object": "x", "match": "record_id", "columns": [str(A)]}}
    )
    for keys in ((("a", "b"),), (("x",),) * 20001):
        with pytest.raises(PolicyError):
            decide(
                P,
                DS,
                "query",
                (g,),
                NOW,
                visible_sets={("x", "record_id"): VisibleSet(False, keys)},
            )
    assert decide(
        P, DS, "query", (g,), NOW, visible_sets={("x", "record_id"): VisibleSet(False, (("x",),))}
    ).relations
    with pytest.raises(PolicyError):
        decide(P, DS, "query", (grant(actions=frozenset({"unknown"})),), NOW)
    with pytest.raises(PolicyError):
        decide(P, DS, "query", (grant(column_default="unknown"),), NOW)
    with pytest.raises(PolicyError):
        decide(P, replace(DS, columns=(DS.columns[0], DS.columns[0])), "query", (), NOW)
    with pytest.raises(PolicyError):
        decide(
            P,
            replace(DS, columns=(replace(DS.columns[0], sensitivity="unknown"),)),
            "query",
            (grant(),),
            NOW,
        )
    assert not decide(P, replace(DS, kind="unknown"), "query", (grant(),), NOW).allowed
