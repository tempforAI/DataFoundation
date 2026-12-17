"""`/api/v1` 路由登记与入口判定(12 §1.5;07 §3.3;12-04)。

每条 `/api/v1` 路由必须用 `page_route(...)` 登记规格:功能点(可空)、资源动作(可空)、是否改状态。
**零值登记即启动失败**:规格里功能点、资源动作都没写又没声明「只要登录」(`LOGIN`),或「是否改状态」
与请求方法不符,`create_app` 都抛 `RouteSpecError`;
没用 `page_route` 直接挂上的 `/api/v1` 路由同样失败。

入口判定顺序(12 §1.5):路由不存在 404 → 未登录 401 → 改状态请求的 CSRF 403 `csrf_failed`
→ 租户停用 403 `tenant_suspended` →(成员与快照在主体解析里)→ 档位(随功能包加)→ 功能点 403
`permission_denied` 且 `details.missing = "feature:<key>"` → 资源动作(权限包 P1-08 接入)。
"""

from __future__ import annotations

import hmac
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.routing import APIRoute
from starlette.routing import BaseRoute

from datafoundation.api.errors import ApiError
from datafoundation.store import DatabaseUnavailable
from datafoundation.tenancy.features import FEATURE_SET
from datafoundation.tenancy.principal import Principal, Unauthenticated, resolve_session

API_PREFIX = "/api/v1"
SPEC_ATTR = "__df_route_spec__"
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# 07 §4.3 资源类型与 §4.2 动作(资源动作由 P1-08 判定;这里只校验写法)。
RESOURCE_TYPES = frozenset(
    {"all", "space", "source", "dataset", "metric", "dashboard", "data_api", "action"}
)
RESOURCE_ACTIONS = frozenset({"discover", "query", "export", "write", "manage"})
F = TypeVar("F", bound=Callable[..., Any])


class RouteSpecError(Exception):
    """路由规格缺失或不合规:启动失败(12-04)。"""


@dataclass(frozen=True)
class RouteSpec:
    feature: str | None = None
    resource: tuple[str, str] | None = None  # (资源类型, 动作),如 ("source", "manage")
    mutating: bool | None = None
    login_only: bool = False

    def validate(self, method: str, path: str) -> None:
        where = f"{method} {path}"
        if self.mutating is None:
            raise RouteSpecError(f"{where}:没有登记是否改状态")
        if self.feature is None and self.resource is None and not self.login_only:
            raise RouteSpecError(f"{where}:规格为零值(功能点、资源动作都没写,也没声明只要登录)")
        if self.feature is not None and self.feature not in FEATURE_SET:
            raise RouteSpecError(f"{where}:未知功能点 {self.feature}")
        if self.resource is not None and (
            self.resource[0] not in RESOURCE_TYPES or self.resource[1] not in RESOURCE_ACTIONS
        ):
            raise RouteSpecError(f"{where}:未知资源动作 {self.resource}")
        if self.mutating == (method.upper() in _SAFE_METHODS):
            raise RouteSpecError(f"{where}:是否改状态与请求方法不符")


LOGIN = RouteSpec(login_only=True, mutating=False)  # 只要登录的只读接口(如 GET /me)


@dataclass(frozen=True)
class CookieNames:
    """Cookie 名只由 DF_PUBLIC_URL 的协议决定(14 §5.4)。"""

    session: str
    csrf: str

    @classmethod
    def for_public_url(cls, public_url: str) -> CookieNames:
        if public_url.startswith("https://"):
            return cls("__Host-df_session", "__Host-df_csrf")
        return cls("df_session", "df_csrf")


def _check_csrf(request: Request, names: CookieNames) -> None:
    """双提交:请求头 `X-CSRF-Token` 必须等于 CSRF Cookie(15 T-23 ③)。Cookie 的签发归 P1-06。"""
    header = request.headers.get("x-csrf-token", "")
    cookie = request.cookies.get(names.csrf, "")
    if not header or not cookie or not hmac.compare_digest(header, cookie):
        raise ApiError("csrf_failed")


def _guard(spec: RouteSpec, method: str) -> Callable[[Request], Any]:
    async def dependency(request: Request) -> Principal:
        state = request.app.state
        token = request.cookies.get(state.cookie_names.session, "")
        try:
            principal = await resolve_session(state.db, token)
        except Unauthenticated:
            raise ApiError("unauthorized") from None
        except DatabaseUnavailable:
            raise ApiError("internal_error") from None
        if method.upper() not in _SAFE_METHODS:
            _check_csrf(request, state.cookie_names)
        if principal.tenant_suspended:
            raise ApiError("tenant_suspended")
        if spec.feature is not None and not principal.has(spec.feature):
            raise ApiError("permission_denied", details={"missing": f"feature:{spec.feature}"})
        request.state.principal = principal
        return principal

    return dependency


def page_route(
    router: APIRouter, method: str, path: str, *, spec: RouteSpec, **kwargs: Any
) -> Callable[[F], F]:
    """登记一条页面接口路由:规格挂在处理函数上,入口判定作为依赖自动加上。"""
    spec.validate(method, API_PREFIX + path)

    def decorator(endpoint: F) -> F:
        setattr(endpoint, SPEC_ATTR, spec)
        dependencies = [*kwargs.pop("dependencies", []), Depends(_guard(spec, method))]
        router.add_api_route(path, endpoint, methods=[method], dependencies=dependencies, **kwargs)
        return endpoint

    return decorator


def current_principal(request: Request) -> Principal:
    """处理函数里取已解析的主体(依赖已执行过)。"""
    principal = getattr(request.state, "principal", None)
    if not isinstance(principal, Principal):
        raise ApiError("unauthorized")
    return principal


def _walk(routes: Sequence[BaseRoute]) -> Iterator[APIRoute]:
    """展开路由树。FastAPI 0.16x 起 `include_router` 不再把子路由展平进 `app.routes`,而是挂一个
    包装对象(`original_router` 指回原路由器);这里只依赖这个属性,不碰其余内部结构。
    约定:页面路由器自带 `/api/v1` 前缀,`create_app` 包含时不再加前缀,
    所以 `route.path` 即完整路径。"""
    for route in routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            yield from _walk(inner.routes)
        elif isinstance(route, APIRoute):
            yield route
        elif isinstance(getattr(route, "routes", None), list):
            yield from _walk(route.routes)  # type: ignore[attr-defined]


def validate_registry(app: FastAPI) -> int:
    """启动时核对:每条 /api/v1 路由都有合规规格;返回核对过的路由数。"""
    count = 0
    for route in _walk(app.routes):
        if not (route.path == API_PREFIX or route.path.startswith(API_PREFIX + "/")):
            continue
        spec = getattr(route.endpoint, SPEC_ATTR, None)
        if not isinstance(spec, RouteSpec):
            raise RouteSpecError(f"{route.path}:没有用 page_route 登记规格")
        for method in route.methods or ():
            spec.validate(method, route.path)
        count += 1
    return count
