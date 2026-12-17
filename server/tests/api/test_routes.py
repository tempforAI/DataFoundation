"""路由登记与功能点规格(12 §1.5;07 §3.3;12-04)。"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import APIRouter
from fastapi.routing import APIRoute

from datafoundation.api.export_openapi import PAGE_ROUTERS
from datafoundation.api.routes import (
    API_PREFIX,
    LOGIN,
    CookieNames,
    RouteSpec,
    RouteSpecError,
    page_route,
    validate_registry,
)
from tests.support.apptest import Client, make_app


@pytest.mark.req("12:12-04")
@pytest.mark.parametrize(
    ("method", "spec", "reason"),
    [
        ("GET", RouteSpec(mutating=False), "零值"),
        ("GET", RouteSpec(feature="df.catalog.view"), "没有登记是否改状态"),
        ("POST", RouteSpec(feature="df.catalog.view", mutating=False), "与请求方法不符"),
        ("GET", RouteSpec(feature="df.catalog.view", mutating=True), "与请求方法不符"),
        ("GET", RouteSpec(feature="df.no_such_feature", mutating=False), "未知功能点"),
        ("GET", RouteSpec(resource=("dataset", "fly"), mutating=False), "未知资源动作"),
    ],
)
def test_invalid_spec_fails_at_registration(method: str, spec: RouteSpec, reason: str) -> None:
    with pytest.raises(RouteSpecError, match=reason):
        page_route(APIRouter(prefix=API_PREFIX), method, "/things", spec=spec)


@pytest.mark.req("12:12-04")
def test_route_added_without_page_route_fails_app_startup() -> None:
    router = APIRouter(prefix=API_PREFIX)

    @router.get("/sneaky")
    def sneaky() -> dict[str, str]:
        return {}

    with pytest.raises(RouteSpecError, match="没有用 page_route 登记规格"):
        make_app(routers=[router])


def _all_page_routes() -> list[tuple[str, str]]:
    found = []
    for router in PAGE_ROUTERS:
        for route in router.routes:
            assert isinstance(route, APIRoute)
            found += [(m, route.path) for m in sorted(route.methods or ())]
    return found


@pytest.fixture
def client() -> Iterator[Client]:
    client = Client(make_app())
    yield client
    client.close()


@pytest.mark.req("12:12-04")
@pytest.mark.parametrize(("method", "path"), _all_page_routes())
def test_every_registered_route_without_session_is_401(
    client: Client, method: str, path: str
) -> None:
    response = client.request(method, path.replace("{", "x").replace("}", ""))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"


@pytest.mark.req("12:12-04")
def test_unauthenticated_beats_csrf_in_decision_order() -> None:
    router = APIRouter(prefix=API_PREFIX)

    @page_route(router, "POST", "/things", spec=RouteSpec(feature="df.catalog.view", mutating=True))
    def create() -> dict[str, str]:
        return {}

    client = Client(make_app(routers=[router]))
    try:
        response = client.post("/api/v1/things")  # 既无会话也无 CSRF 头
        assert response.status_code == 401
        assert client.get("/api/v1/things").status_code == 404  # 方法不对:按路由不存在
    finally:
        client.close()


def test_registry_sees_routes_inside_included_routers() -> None:
    LOGIN.validate("GET", "/api/v1/me")
    assert validate_registry(make_app()) == len(_all_page_routes()) >= 1


def test_cookie_names_follow_public_url_scheme() -> None:
    assert CookieNames.for_public_url("https://df.example.test").session == "__Host-df_session"
    assert CookieNames.for_public_url("http://df.example.test").csrf == "df_csrf"
