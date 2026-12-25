"""Actual browser app route, origin headers, immutable assets and no other file access."""

from pathlib import Path
from typing import cast

import pytest

from datafoundation.api.app import create_app
from datafoundation.config import Role, load_settings
from datafoundation.store import Database
from tests.support.apptest import Client, NoDatabase, StaticReadiness
from tests.support.env import base_env


@pytest.mark.req("13:13-06")
def test_browser_application_static_paths(tmp_path: Path) -> None:
    root = tmp_path / "web"
    root.mkdir()
    (root / "index.html").write_text("<!doctype html><h1>sample application</h1>")
    assets = root / "assets"
    assets.mkdir()
    (assets / "index-AbCd1234.js").write_text("export const sample = 1;")
    outside = tmp_path / "private"
    outside.write_text("never expose")
    (assets / "escape-AbCd1234.js").symlink_to(outside)
    (root / "environment.txt").write_text("never expose config")
    settings = load_settings(base_env(), Role.SERVER)
    client = Client(
        create_app(settings, cast(Database, NoDatabase()), StaticReadiness(), web_root=root)
    )
    try:
        assert client.get("/").headers["location"] == "/app/"
        assert client.get("/app").headers["location"] == "/app/"
        for url in ("/app/", "/app/datasets/example", "/app/sql?tab=console"):
            page = client.get(url)
            assert page.status_code == 200 and "sample application" in page.text
            assert page.headers["cache-control"] == "no-store"
            assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
            assert "script-src 'self'" in page.headers["content-security-policy"]
            assert page.headers["x-frame-options"] == "DENY"
            assert page.headers["x-content-type-options"] == "nosniff"
        res = client.get("/app/assets/index-AbCd1234.js")
        assert res.status_code == 200 and "immutable" in res.headers["cache-control"]
        assert "export const sample" in res.text
        for url in (
            "/app/assets/escape-AbCd1234.js",
            "/app/assets/unknown.js",
            "/app/assets/../environment.txt",
            "/app/environment.txt",
            "/app/%2e%2e/private",
            "/app/assets/abc/def-AbCd1234.js",
            "/unrelated",
        ):
            res = client.get(url)
            assert res.status_code == 404 and "never expose" not in res.text
        assert client.get("/api/v1/me").status_code == 401
        assert client.post("/sso/logout").status_code == 403
        assert (
            client.post(
                "/sso/logout", cookies={"df_csrf": "a"}, headers={"x-csrf-token": "b"}
            ).status_code
            == 403
        )
        assert client.get("/sso/logged-out").status_code == 200
    finally:
        client.close()


def test_absent_build_is_not_fake_success(tmp_path: Path) -> None:
    settings = load_settings(base_env(), Role.SERVER)
    client = Client(
        create_app(settings, cast(Database, NoDatabase()), StaticReadiness(), web_root=tmp_path)
    )
    try:
        assert client.get("/app/").status_code == 503
    finally:
        client.close()
