from datetime import timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from sqlglot import exp

from datafoundation.api.app import create_app
from datafoundation.config import Role, load_settings
from datafoundation.policy.decision import PolicyError
from datafoundation.policy.explain import decide_with_visibility, explain_result
from datafoundation.policy.repository import Snapshot, load_app_snapshot
from datafoundation.policy.route_context import _error
from datafoundation.policy.routes import _csv_value, _filter_columns
from datafoundation.store import Database
from datafoundation.store.db import Row
from datafoundation.tenancy.features import FEATURE_SET
from datafoundation.tenancy.principal import Principal, Unauthenticated
from tests.policy.test_attributes import AttrDb, AttrTx
from tests.policy.test_decision import DS, NOW, A, P, grant
from tests.policy.test_repository import DS as REGISTERED
from tests.policy.test_repository import T, U
from tests.support.apptest import Client, StaticReadiness
from tests.support.env import base_env


class RouteTx(AttrTx):
    async def fetch(self, sql: str, *args: object) -> list[Row]:
        if "FULL JOIN df.feature_grants" in sql:
            return [
                dict(
                    role_key="owner",
                    name="Owner",
                    builtin=True,
                    member_count=1,
                    features=[],
                    dangling=False,
                ),
                dict(
                    role_key="sales",
                    name="Sales",
                    builtin=False,
                    member_count=1,
                    features=list(self.features),
                    dangling=False,
                ),
            ]
        if "FROM df.user_attributes ORDER BY" in sql:
            return [self.attribute] if self.attribute else []
        if "SELECT id,name,email,department_id FROM df.org_members" in sql:
            return [dict(id=U, name="Owner", email="owner@example.test", department_id=None)]
        if "SELECT id,lower(email)" in sql:
            return [dict(id=U, email="owner@example.test")]
        if "SELECT key,value_type,multi" in sql:
            return [self.attribute] if self.attribute else []
        if "SELECT id,parent_id,code" in sql:
            return await super().fetch(sql, *args)
        if "FROM df.user_attributes a" in sql and self.attribute:
            return [dict(self.attribute, value_list=self.values.get(U))]
        return await super().fetch(sql, *args)

    async def fetchrow(self, sql: str, *args: object) -> Row | None:
        if "FROM df.apps" in sql:
            return {"status": "active"} if args == (U,) else None
        return await super().fetchrow(sql, *args)

    async def fetchval(self, sql: str, *args: object) -> object:
        if "count(*) FROM df.user_attributes" in sql:
            return 1 if self.attribute else 0
        if "count(*) FROM df.org_members" in sql:
            return 1
        if "SELECT doc FROM df.zens_ontology_cache" in sql:
            return None
        result = await super().fetchval(sql, *args)
        if "UPDATE df.tenants" in sql and self.tenant is not None:
            self.tenant = dict(self.tenant, policy_version=self.version)
        if self.grant and ("INSERT INTO df.grants" in sql or "UPDATE df.grants" in sql):
            self.grant.update(created_by=U, created_at=NOW, updated_at=NOW)
        return result

    async def execute(self, sql: str, *args: object) -> str:
        result = await super().execute(sql, *args)
        if self.attribute and "INSERT INTO df.user_attributes" in sql:
            self.attribute = dict(self.attribute, created_at=NOW, updated_at=NOW)
        return result


class RouteDb(AttrDb):
    def __init__(self) -> None:
        self.tx = RouteTx()


@pytest.fixture
def routed(monkeypatch: pytest.MonkeyPatch) -> tuple[Client, RouteDb]:
    async def resolve(_db: Database, session: str) -> Principal:
        if session not in {"owner", "member"}:
            raise Unauthenticated
        features = FEATURE_SET if session == "owner" else frozenset({"df.catalog.view"})
        return Principal(
            T,
            "Test",
            "active",
            uuid4(),
            U,
            "Owner",
            "owner@example.test",
            session,
            frozenset({session}),
            features,
            None,
            NOW + timedelta(hours=1),
        )

    monkeypatch.setattr("datafoundation.api.routes.resolve_session", resolve)
    db = RouteDb()
    settings = load_settings(base_env(DF_PUBLIC_URL="http://df.test"), Role.SERVER)
    client = Client(create_app(settings, cast(Database, db), StaticReadiness()))
    return client, db


def auth(session: str = "owner", *, csrf: bool = True) -> dict[str, Any]:
    return {
        "cookies": {"df_session": session, "df_csrf": "cs"},
        "headers": {"X-CSRF-Token": "cs"} if csrf else {},
    }


def test_routes_registered_and_grants(routed: tuple[Client, RouteDb]) -> None:
    client, db = routed
    try:
        assert client.get("/api/v1/permission-catalog").status_code == 401
        assert len(client.get("/api/v1/permission-catalog", **auth()).json()["items"]) == 16
        assert client.get("/api/v1/grants", **auth("member")).status_code == 403
        body = {
            "subject": {"type": "everyone"},
            "resource": {"type": "dataset", "ref": "raw.items"},
            "actions": ["query"],
            "row_filter": {"col": "region", "op": "eq", "value": "east"},
        }
        assert client.post("/api/v1/grants", json=body, **auth(csrf=False)).status_code == 403
        created = client.post("/api/v1/grants", json=body, **auth())
        assert created.status_code == 201, created.text
        g = created.json()
        gid = g["id"]
        assert g["row_filter"]["col"] == "region" and g["status"] == "active"
        assert client.get(f"/api/v1/grants/{gid}", **auth()).status_code == 200
        assert (
            client.get(
                "/api/v1/grants?resource_type=dataset&resource_ref=raw.items", **auth()
            ).json()["total"]
            == 1
        )
        assert client.get("/api/v1/grants?status=expired", **auth()).json()["total"] == 0
        assert (
            client.post("/api/v1/grants", json=body | {"version": 1}, **auth()).status_code == 422
        )
        assert (
            client.request("PUT", f"/api/v1/grants/{gid}", json=body, **auth()).status_code == 422
        )
        assert (
            client.request(
                "PUT", f"/api/v1/grants/{gid}", json=body | {"version": 1}, **auth()
            ).status_code
            == 200
        )
        assert client.delete(f"/api/v1/grants/{gid}?version=1", **auth()).status_code == 409
        assert client.delete(f"/api/v1/grants/{gid}?version=2", **auth()).status_code == 204
        assert client.get(f"/api/v1/grants/{gid}", **auth()).status_code == 404
        assert (
            client.post(
                "/api/v1/grants", json=body | {"actions": ["unknown"]}, **auth()
            ).status_code
            == 422
        )
        assert db.tx.audit[:3] == ["grant.create", "grant.update", "grant.delete"]
        assert client.get("/api/v1/feature-grants", **auth()).status_code == 200
        assert (
            client.request(
                "PUT",
                "/api/v1/feature-grants/sales",
                json={"features": ["df.catalog.view"]},
                **auth(),
            ).status_code
            == 200
        )
        assert (
            client.request(
                "PUT", "/api/v1/feature-grants/owner", json={"features": []}, **auth()
            ).status_code
            == 422
        )
    finally:
        client.close()


def test_routes_attributes_explain_and_import(routed: tuple[Client, RouteDb]) -> None:
    client, db = routed
    try:
        attr = client.post(
            "/api/v1/user-attributes",
            json={"key": "region", "label": "Region", "value_type": "string", "source": "manual"},
            **auth(),
        )
        assert attr.status_code == 201, attr.text
        aid = attr.json()["id"]
        assert client.get("/api/v1/user-attributes", **auth()).json()["total"] == 1
        assert client.get(f"/api/v1/user-attributes/{aid}/values", **auth()).status_code == 200
        patched = client.request(
            "PATCH", f"/api/v1/user-attributes/{aid}", json={"label": "Area"}, **auth()
        )
        assert patched.status_code == 200, patched.text
        assert (
            client.request(
                "PUT",
                f"/api/v1/user-attributes/{aid}/values/{U}",
                json={"value_list": ["east"]},
                **auth(),
            ).status_code
            == 200
        )
        assert (
            client.delete(f"/api/v1/user-attributes/{aid}/values/{U}", **auth()).status_code == 204
        )
        assert client.delete(f"/api/v1/user-attributes/{aid}", **auth()).status_code == 204
        assert client.get(f"/api/v1/user-attributes/{aid}/values", **auth()).status_code == 404
        imported = client.post(
            "/api/v1/user-attributes",
            json={"key": "region", "label": "Region", "value_type": "string", "source": "import"},
            **auth(),
        )
        aid = imported.json()["id"]
        assert (
            client.post(
                f"/api/v1/user-attributes/{aid}/import",
                files={
                    "file": ("values.csv", b"email,value\nowner@example.test,north\n", "text/csv")
                },
                **auth(),
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/api/v1/user-attributes/{aid}/import",
                files={
                    "file": ("values.csv", b"email,value\nunknown@example.test,north\n", "text/csv")
                },
                **auth(),
            ).status_code
            == 422
        )
        bad_import = client.post(f"/api/v1/user-attributes/{aid}/import", json={}, **auth())
        assert bad_import.status_code == 400
        assert (
            client.request(
                "PUT",
                f"/api/v1/user-attributes/{aid}/values/{U}",
                json={"value_list": ["east"]},
                **auth(),
            ).status_code
            == 422
        )
        assert client.get("/api/v1/me/permissions", **auth()).status_code == 200
        assert (
            client.post(
                "/api/v1/me/permissions/explain", json={"dataset": "raw.items"}, **auth()
            ).status_code
            == 200
        )
        admin = {
            "subject": {"type": "member", "id": str(U)},
            "resource": {"type": "dataset", "id": str(REGISTERED)},
        }
        assert client.post("/api/v1/policy/explain", json=admin, **auth()).status_code == 200
        assert (
            client.post("/api/v1/policy/explain", json=admin, **auth("member")).status_code == 403
        )
        assert (
            client.post(
                "/api/v1/policy/explain",
                json=admin | {"subject": {"type": "app", "id": str(U)}},
                **auth(),
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/v1/me/permissions/explain", json={"dataset": "unknown"}, **auth()
            ).status_code
            == 404
        )
        assert "policy.explain" in db.tx.audit
    finally:
        client.close()


@pytest.mark.asyncio
async def test_visibility_resolver_does_not_expose_keys() -> None:
    g = grant(
        row_filter={"inherit_object": {"object": "item", "match": "identity", "columns": [str(A)]}}
    )
    snap = Snapshot(P, (g,), (DS,))
    with pytest.raises(PolicyError, match="zens_unavailable"):
        await decide_with_visibility(snap, DS, "query", NOW, None)

    async def provider(
        tenant: UUID, user: UUID, version: int, obj: str, match: str
    ) -> tuple[bool, tuple[tuple[str, ...], ...], frozenset[str]]:
        assert tenant == P.tenant_id and user == P.user_id
        assert (version, obj, match) == (0, "item", "identity")
        return False, (("sensitive-identity",),), frozenset({"private"})

    result = await decide_with_visibility(snap, DS, "query", NOW, provider)
    assert "sensitive-identity" not in str(explain_result(snap, DS, result, privileged=True))
    assert "private" not in str(explain_result(snap, DS, result, privileged=False))
    assert result.rows.find(exp.Exists) is not None


@pytest.mark.asyncio
async def test_app_snapshot_failure() -> None:
    db = RouteDb()
    with pytest.raises(PolicyError):
        await load_app_snapshot(cast(Database, db), T, uuid4())


def test_input_filter_and_errors() -> None:
    names = {"region": "id"}
    assert _filter_columns(
        {"not": {"any": [{"col": "region", "op": "eq", "value": "x"}]}}, names
    ) == {"not": {"any": [{"col": "id", "op": "eq", "value": "x"}]}}
    assert _filter_columns({"inherit_object": {"columns": ["region"]}}, names) == {
        "inherit_object": {"columns": ["id"]}
    }
    invalid: tuple[object, ...] = (
        {},
        {"not": 1},
        {"any": []},
        {"inherit_object": []},
        {"inherit_object": {"columns": [2]}},
    )
    for value in invalid:
        with pytest.raises(PolicyError):
            _filter_columns(value, names)
    assert _csv_value("1.25", "number") == 1.25
    assert _csv_value("2", "number") == 2
    assert _csv_value("TRUE", "boolean") is True
    assert _error(PolicyError("organization unavailable")).status == 503
