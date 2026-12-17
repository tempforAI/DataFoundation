"""单元用例的应用装配:真实的 `create_app`,连接池换成不会被用到的占位(不登录的请求不碰库)。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Sequence
from typing import Any, cast

import httpx
from fastapi import APIRouter, FastAPI

from datafoundation.api.app import create_app
from datafoundation.config import Role, load_settings
from datafoundation.store import Database
from tests.support.env import base_env


class StaticReadiness:
    def __init__(self, checks: dict[str, str] | None = None, warnings: Sequence[str] = ()) -> None:
        self._checks = checks or dict.fromkeys(
            ("database", "migrations", "master_key", "data_dirs", "extensions"), "ok"
        )
        self._warnings = list(warnings)

    async def checks(self) -> dict[str, str]:
        return dict(self._checks)

    async def paired(self) -> bool:
        return True

    async def warnings(self) -> list[str]:
        return list(self._warnings)


class NoDatabase:
    """任何访问都说明用例写错了(本应在碰库之前就返回)。"""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"单元用例不应访问元数据库:{name}")


def make_app(
    routers: Sequence[APIRouter] | None = None,
    readiness: StaticReadiness | None = None,
    **env: str,
) -> FastAPI:
    settings = load_settings(base_env(**env), Role.SERVER)
    kwargs: dict[str, Any] = {} if routers is None else {"routers": routers}
    return create_app(
        settings, cast(Database, NoDatabase()), readiness or StaticReadiness(), **kwargs
    )


class Client:
    """同步外壳下的 httpx ASGI 客户端(不用 starlette.testclient:它在本版本要求另装 httpx2)。

    自带事件循环;live 用例把连接池也开在 `client.loop` 上,池与请求在同一个循环里。
    """

    def __init__(self, app: FastAPI, loop: asyncio.AbstractEventLoop | None = None) -> None:
        self.loop = loop or asyncio.new_event_loop()
        self._client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://df.test",
        )

    def run[R](self, awaitable: Awaitable[R]) -> R:
        async def wrapper() -> R:
            return await awaitable

        return self.loop.run_until_complete(wrapper())

    def request(
        self, method: str, url: str, *, cookies: dict[str, str] | None = None, **kwargs: Any
    ) -> httpx.Response:
        # httpx 已不建议按请求传 cookies(告警即失败),这里直接拼 Cookie 头,客户端不留状态。
        if cookies:
            headers = dict(kwargs.pop("headers", None) or {})
            headers["cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
            kwargs["headers"] = headers
        return self.run(self._client.request(method, url, **kwargs))

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("POST", url, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> httpx.Response:
        return self.request("DELETE", url, **kwargs)

    def close(self) -> None:
        self.run(self._client.aclose())
        self.loop.close()
