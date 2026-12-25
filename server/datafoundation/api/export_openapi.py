"""构建期导出页面接口的 OpenAPI 文档(13 §2.6 第 1 条)。

    python -m datafoundation.api.export_openapi --out ../web/src/api/openapi.json

只导出 `/api/v1` 下的路由:`/open/v1`(数据接口)、`/zens/v1`(主程序调用)不给页面用,
也不进前端类型。运行中的 df-server 关闭 `/docs`、`/redoc`、`/openapi.json`(13-04,《15》最小暴露),
所以接口目录只在构建期由本脚本产出。输出键排序、两格缩进、末尾换行,保证同一输入逐字节相同,
`npm run api:check` 才能用 `git diff --exit-code` 判断前端类型是否过期(13-03)。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI
from fastapi.openapi.utils import get_openapi

from datafoundation.actions import routes as actions_routes
from datafoundation.ai import catalog_routes, connect_routes
from datafoundation.ai import settings_routes as ai_settings_routes
from datafoundation.api import audit_routes, me, queries, settings_routes, work_routes
from datafoundation.connect import catalog_routes as catalog_pages
from datafoundation.connect import (
    discovery_routes,
    source_object_routes,
    source_routes,
    source_sample_routes,
)
from datafoundation.connect.files import routes as file_routes
from datafoundation.connect.http import dataset_routes
from datafoundation.connect.master_sync.routes import create_master_router
from datafoundation.gateway.exports import routes as export_routes
from datafoundation.pipeline import lineage_routes
from datafoundation.policy import routes as policy_routes

API_PREFIX = "/api/v1"
TITLE = "DataFoundation 页面接口"
SCHEMA_VERSION = "0.1.0"

# 页面接口路由清单:P1-03 起各模块在这里登记自己的 `/api/v1` 路由器。
# 导出与应用装配都只认这一份清单,避免「服务上有、类型里没有」。
PAGE_ROUTERS: tuple[APIRouter, ...] = (
    me.router,
    policy_routes.router,
    file_routes.router,
    queries.router,
    actions_routes.router,
    dataset_routes.router,
    export_routes.router,
    source_routes.router,
    discovery_routes.router,
    source_object_routes.router,
    source_sample_routes.router,
    connect_routes.router,
    catalog_routes.router,
    catalog_pages.router,
    lineage_routes.router,
    audit_routes.router,
    work_routes.router,
    settings_routes.router,
    ai_settings_routes.router,
    create_master_router(),
)


def build_app(routers: Sequence[APIRouter] = PAGE_ROUTERS) -> FastAPI:
    """只为导出而装配的应用;接口目录路由全部关闭,与运行时一致。"""
    app = FastAPI(
        title=TITLE, version=SCHEMA_VERSION, docs_url=None, redoc_url=None, openapi_url=None
    )
    for router in routers:
        app.include_router(router)
    return app


def page_schema(app: FastAPI) -> dict[str, Any]:
    """只含 `/api/v1` 路由的 OpenAPI 文档;组件只留这些路由(传递)引用到的模型。

    先整份生成再裁剪,而不是挑路由对象:路由的内部表示随 FastAPI 版本变化(0.16x 起
    include_router 不再展开成扁平路由),按文档裁剪只依赖 OpenAPI 本身的结构。
    """
    schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
    paths = {
        path: item
        for path, item in schema.get("paths", {}).items()
        if path == API_PREFIX or path.startswith(API_PREFIX + "/")
    }
    schema["paths"] = paths
    components = schema.get("components", {})
    models = components.get("schemas", {})
    keep: set[str] = set()
    pending = _refs(paths)
    while pending:
        name = pending.pop()
        if name in keep or name not in models:
            continue
        keep.add(name)
        pending |= _refs(models[name])
    if models:
        components["schemas"] = {name: models[name] for name in sorted(keep)}
        if not components["schemas"]:
            del components["schemas"]
    if "components" in schema and not schema["components"]:
        del schema["components"]
    return schema


def _refs(node: Any) -> set[str]:
    """收集节点里所有 `#/components/schemas/<名>` 引用的名字。"""
    found: set[str] = set()
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            ref = current.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
                found.add(ref.rsplit("/", 1)[1])
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)
    return found


def render(schema: dict[str, Any]) -> str:
    return json.dumps(schema, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导出 /api/v1 的 OpenAPI 文档(13 §2.6)")
    parser.add_argument(
        "--out", type=Path, required=True, help="输出文件,如 web/src/api/openapi.json"
    )
    args = parser.parse_args(argv)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(render(page_schema(build_app())), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
