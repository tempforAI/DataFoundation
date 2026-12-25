"""df-server 的应用工厂(02 §5.1;12 §1;14 §8.1)。

`create_app` 只做装配,不碰环境变量、不开连接:配置、连接池、就绪探针、时钟都由调用方传入
(`datafoundation.startup` 在自检与迁移通过后调用;测试直接传桩)。装配内容:
- 关闭 `/docs`、`/redoc`、`/openapi.json`(13-04,15 最小暴露);
- 统一错误体处理(`api.errors`)与请求上下文中间件(`api.middleware`,包在最外层);
- 健康检查路由与 `PAGE_ROUTERS` 里登记的全部页面接口路由;
- 启动核对路由规格(12-04:零值规格或未登记即 `RouteSpecError`,进程起不来)。

新模块加页面接口:在自己的模块里建 `APIRouter(prefix="/api/v1")`,用
`api.routes.page_route` 登记每条路由,
再把路由器加进 `api.export_openapi.PAGE_ROUTERS` 并执行 `cd web && npm run api:update`。
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from fastapi import APIRouter, FastAPI

from datafoundation.api import health
from datafoundation.api.errors import install_error_handlers
from datafoundation.api.export_openapi import PAGE_ROUTERS, SCHEMA_VERSION, TITLE
from datafoundation.api.middleware import RequestContextMiddleware
from datafoundation.api.routes import CookieNames, validate_registry
from datafoundation.api.web import WEB_ROOT, create_web_router
from datafoundation.bridge import protocol_health
from datafoundation.bridge.protocol import ProtocolContext, create_protocol_router
from datafoundation.bridge.sso import SsoFlow
from datafoundation.bridge.sso_routes import create_sso_router
from datafoundation.clock import SYSTEM_CLOCK, Clock
from datafoundation.config import Settings
from datafoundation.gateway.service import QueryService
from datafoundation.store import Database


def create_app(
    settings: Settings,
    db: Database,
    readiness: health.ReadinessProbe,
    *,
    clock: Clock = SYSTEM_CLOCK,
    routers: Sequence[APIRouter] = PAGE_ROUTERS,
    sso: SsoFlow | None = None,
    protocol: ProtocolContext | None = None,
    query_service: QueryService | None = None,
    web_root: Path = WEB_ROOT,
) -> FastAPI:
    app = FastAPI(
        title=TITLE, version=SCHEMA_VERSION, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.settings = settings
    app.state.db = db
    app.state.readiness = readiness
    app.state.clock = clock
    if query_service is not None:
        app.state.query_service = query_service
    app.state.cookie_names = CookieNames.for_public_url(str(settings.public_url))
    install_error_handlers(app)
    app.include_router(health.router)
    app.include_router(protocol_health.router)
    for router in routers:
        app.include_router(router)
    if sso is not None:
        app.include_router(create_sso_router(sso))
    if protocol is not None:
        app.include_router(create_protocol_router(protocol))
    app.include_router(create_web_router(settings, db, web_root))
    validate_registry(app)
    app.add_middleware(RequestContextMiddleware, trust_proxy=bool(settings.trust_proxy))
    return app
