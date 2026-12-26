"""页面接口骨架连真库:`/me`、入口判定顺序、CSRF、`/readyz`(12 §1.5、§2.1;12-04、12-05;14 §8.1)。"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI

from datafoundation import __version__
from datafoundation.api.app import create_app
from datafoundation.api.routes import API_PREFIX, RouteSpec, page_route
from datafoundation.config import Role, load_settings
from datafoundation.startup import (
    EXTENSION_LOCK_NAME,
    Readiness,
    duckdb_version,
    extension_platform,
)
from datafoundation.store import Database
from datafoundation.store import migrate as migrations
from tests.support.apptest import Client
from tests.support.env import base_env
from tests.support.metadb import MetaCluster, MetaDb
from tests.support.metadb_fixtures import APP_VERSION
from tests.support.tenants import Member, ensure_test_pair, new_member, new_tenant

pytestmark = pytest.mark.live
SESSION = "df_session"  # DF_PUBLIC_URL 为 http 时的 Cookie 名(14 §5.4)
CSRF = "df_csrf"


def _probe_router() -> APIRouter:
    router = APIRouter(prefix=API_PREFIX)

    @page_route(router, "GET", "/probe/sql", spec=RouteSpec(feature="df.sql.use", mutating=False))
    def sql_page() -> dict[str, str]:
        return {"ok": "sql"}

    @page_route(
        router, "POST", "/probe/write", spec=RouteSpec(feature="df.catalog.view", mutating=True)
    )
    def write() -> dict[str, str]:
        return {"ok": "write"}

    return router


@dataclass
class Live:
    client: Client
    db: Database
    app: FastAPI
    meta: MetaDb

    def member(self, tenant: uuid.UUID, **kwargs: object) -> Member:
        return self.client.run(new_member(self.db, tenant, **kwargs))  # type: ignore[arg-type]

    def tenant(self) -> uuid.UUID:
        return self.client.run(new_tenant(self.db))


def _fake_extensions(root: Path) -> Path:
    found = root / f"v{duckdb_version()}" / extension_platform()
    found.mkdir(parents=True)
    body = b"ext"
    (found / "ducklake.duckdb_extension").write_bytes(body)
    digest = hashlib.sha256(body).hexdigest()
    (root / EXTENSION_LOCK_NAME).write_text(f"ducklake abc {digest} MIT\n", encoding="utf-8")
    return root


@pytest.fixture
def live(migrated_db: MetaDb, tmp_path: Path) -> Iterator[Live]:
    env = base_env(
        db_url=migrated_db.app_dsn,
        admin_url=migrated_db.owner_dsn,
        DF_PUBLIC_URL="http://df.example.test",
        DF_ZENS_WEB_URL="https://zens-web.example.test",
    )
    settings = load_settings(env, Role.SERVER)
    loop = asyncio.new_event_loop()  # 连接池与请求必须在同一个事件循环里
    db = loop.run_until_complete(
        Database.open(migrated_db.app_secret, max_size=3, application_name="df-test")
    )
    data_root = tmp_path / "data"
    for name in ("lake", "files", "incoming"):
        (data_root / name).mkdir(parents=True)
    readiness = Readiness(settings, db, Role.SERVER, data_root, _fake_extensions(tmp_path / "ext"))
    app = create_app(settings, db, readiness, routers=[*_default_routers(), _probe_router()])
    client = Client(app, loop)
    try:
        yield Live(client, db, app, migrated_db)
    finally:
        client.run(db.close())
        client.close()


def _default_routers() -> list[APIRouter]:
    from datafoundation.api.export_openapi import PAGE_ROUTERS

    return list(PAGE_ROUTERS)


def _cookies(member: Member, csrf: str | None = None) -> dict[str, str]:
    cookies = {SESSION: member.token}
    if csrf is not None:
        cookies[CSRF] = csrf
    return cookies


@pytest.mark.req("12:12-04")
def test_me_returns_principal_features_and_deployment(live: Live) -> None:
    tenant = live.tenant()
    member = live.member(tenant, identity="admin", department="销售部")
    response = live.client.get("/api/v1/me", cookies=_cookies(member))
    assert response.status_code == 200, response.text
    me = response.json()
    assert me["user"]["id"] == str(member.user_id)
    assert me["user"]["identity"] == "admin"
    assert me["user"]["department"]["name"] == "销售部"
    assert me["tenant"] == {"id": str(tenant), "name": "测试机构"}
    assert len(me["features"]) == 16
    assert me["deployment"] == {
        "mode": "single",
        "tier": 1,
        "worker": False,
        "phase_features": [],
        "lake_enabled": False,
        "push_enabled": False,
        "proxy_enabled": False,
    }
    assert me["timezone"] == "Asia/Shanghai"
    assert me["limits"]["web"] == {"timeout_seconds": 30, "max_rows": 10000}
    assert me["limits"]["export"] == {"timeout_seconds": 300, "max_rows": 1000000}
    assert me["zens"] == {"web_url": "https://zens-web.example.test"}
    assert me["versions"] == {"app": __version__}
    assert {"code": "http_not_tls", "level": "warning"} in me["notices"]
    assert {"code": "ai_fake_provider", "level": "info"} in me["notices"]


@pytest.mark.req("12:12-04")
def test_missing_feature_is_403_with_missing_detail(live: Live) -> None:
    member = live.member(live.tenant())
    response = live.client.get("/api/v1/probe/sql", cookies=_cookies(member))
    assert response.status_code == 403
    assert response.json()["error"] == {
        "code": "permission_denied",
        "message": "没有权限",
        "details": {"missing": "feature:df.sql.use"},
    }


@pytest.mark.req("12:12-05")
def test_csrf_required_for_unsafe_methods(live: Live) -> None:
    member = live.member(live.tenant())
    url = "/api/v1/probe/write"
    missing = live.client.post(url, cookies=_cookies(member, "c1"))
    wrong = live.client.post(url, cookies=_cookies(member, "c1"), headers={"X-CSRF-Token": "c2"})
    ok = live.client.post(url, cookies=_cookies(member, "c1"), headers={"X-CSRF-Token": "c1"})
    assert [missing.status_code, wrong.status_code, ok.status_code] == [403, 403, 200]
    assert missing.json()["error"]["code"] == "csrf_failed"


def test_suspended_tenant_is_403_after_csrf(live: Live) -> None:
    tenant = live.tenant()
    member = live.member(tenant)
    live.client.run(
        live.meta.super_execute(
            "UPDATE df.tenants SET status = 'suspended', suspended_reason = 'operator'"
            " WHERE id = $1",
            tenant,
        )
    )
    no_csrf = live.client.post("/api/v1/probe/write", cookies=_cookies(member))
    assert no_csrf.json()["error"]["code"] == "csrf_failed"  # CSRF 在租户停用之前判
    response = live.client.get("/api/v1/me", cookies=_cookies(member))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "tenant_suspended"


def test_session_of_another_tenant_cannot_leak_into_this_one(live: Live) -> None:
    a, b = live.tenant(), live.tenant()
    member_a = live.member(a)
    live.member(b)
    me = live.client.get("/api/v1/me", cookies=_cookies(member_a)).json()
    assert me["tenant"]["id"] == str(a)


@pytest.mark.req("14:14-30")
def test_readyz_against_real_database(live: Live) -> None:
    response = live.client.get("/readyz")
    body = response.json()
    assert body["checks"]["database"] == "ok"
    assert body["checks"]["migrations"] == "ok"
    assert (
        body["checks"]["master_key"] == "master_key_mismatch"
    )  # 还没启动过:金丝雀不存在,只核对不写
    assert body["checks"]["data_dirs"] == "lake_not_readonly"  # 测试目录可写,不是只读挂载
    assert body["checks"]["extensions"] == "ok"
    assert response.status_code == 503
    assert body["paired"] is False
    assert live.meta.name not in response.text  # 不出现库名、地址、路径(15 T-10)
    assert "127.0.0.1" not in response.text and "/data" not in response.text
    ext_health = live.client.get("/zens/v1/health")
    assert ext_health.status_code == 200
    assert ext_health.json()["status"] == "degraded"
    assert ext_health.json()["message"] == "master_key_mismatch"
    assert ext_health.headers["X-Request-ID"]
    assert live.meta.name not in ext_health.text and "127.0.0.1" not in ext_health.text


def test_readyz_pairing_is_local_state_not_tenant_count(live: Live) -> None:
    # Valid local paired platform state before a tenant has installed.
    live.client.run(ensure_test_pair(live.db))
    assert live.client.get("/readyz").json()["paired"] is True
    live.tenant()

    async def disable() -> None:
        async with live.db.platform() as tx:
            assert await tx.fetchval("SELECT count(*) FROM df.list_tenants()") == 1
            await tx.execute("UPDATE df.zens_link SET state='disabled' WHERE id=1")

    live.client.run(disable())
    assert live.client.get("/readyz").json()["paired"] is False


def test_readyz_reports_pending_migrations(
    meta_cluster: MetaCluster, live: Live, tmp_path: Path
) -> None:
    files = migrations.load_migrations()
    assert files and APP_VERSION
    readiness: Readiness = live.app.state.readiness
    readiness.migrations_ttl = 0
    live.client.run(
        live.meta.super_execute(
            "DELETE FROM df.df_schema_migrations WHERE version = $1", files[-1].version
        )
    )
    assert live.client.get("/readyz").json()["checks"]["migrations"] == "pending"
    ext_health = live.client.get("/zens/v1/health")
    assert ext_health.status_code == 200
    assert ext_health.json()["status"] == "degraded" and ext_health.json()["message"] == "pending"
