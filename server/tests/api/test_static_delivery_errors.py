"""Normal static delivery contracts through the real application and ASGI client.

Only owned tiny build files and documented ordinary GET paths are used. These
cases cover successful delivery and two deployment/resource failures, not the
entire G1-05 gate, real browsers, authentication, or rejected path handling.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from mimetypes import guess_type
from pathlib import Path
from typing import cast
from uuid import UUID

import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.api.error_codes import ERROR_STATUS
from datafoundation.config import Role, load_settings
from datafoundation.store import Database
from tests.support.apptest import Client, NoDatabase, StaticReadiness
from tests.support.doc_errors import conflicting_codes, doc_error_codes
from tests.support.env import base_env

_INDEX = b"<!doctype html><html><title>tiny app</title><p>sample build</p></html>\n"
_ASSET_NAME = "sample-AbCd1234.js"
_ASSET_BODY = b"export const sample = 1;\n"
_PAGE_HEADERS = {
    "content-security-policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; "
        "base-uri 'none'; form-action 'self' https://zens.example.test; frame-ancestors 'none'"
    ),
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    "referrer-policy": "same-origin",
    "strict-transport-security": "max-age=31536000",
}


def _build_root(tmp_path: Path, *, installed: bool) -> Path:
    root = tmp_path / "web"
    root.mkdir()
    if installed:
        (root / "index.html").write_bytes(_INDEX)
        assets = root / "assets"
        assets.mkdir()
        (assets / _ASSET_NAME).write_bytes(_ASSET_BODY)
    return root


@contextmanager
def _client(root: Path) -> Iterator[Client]:
    settings = load_settings(base_env(), Role.SERVER)
    client = Client(
        create_app(settings, cast(Database, NoDatabase()), StaticReadiness(), web_root=root)
    )
    try:
        yield client
    finally:
        client.close()


def _assert_page_headers(response: httpx.Response, *, cache_control: str) -> str:
    for name, value in _PAGE_HEADERS.items():
        assert response.headers.get_list(name) == [value]
    assert response.headers.get_list("cache-control") == [cache_control]
    request_id = response.headers["x-request-id"]
    assert response.headers.get_list("x-request-id") == [request_id]
    parsed = UUID(request_id)
    assert parsed.version == 4
    assert str(parsed) == request_id
    assert request_id not in response.text
    return request_id


@pytest.mark.req("13:13-06")
@pytest.mark.parametrize("path", ["/app/", "/app/catalog", "/app/sql?tab=console"])
def test_existing_app_pages_keep_html_and_no_store(tmp_path: Path, path: str) -> None:
    root = _build_root(tmp_path, installed=True)
    seen: set[str] = set()
    with _client(root) as client:
        for _ in range(2):
            response = client.get(path)
            assert response.status_code == 200
            assert response.content == _INDEX
            assert response.headers["content-type"] == "text/html; charset=utf-8"
            seen.add(_assert_page_headers(response, cache_control="no-store"))
    assert len(seen) == 2


@pytest.mark.req("13:13-06")
def test_existing_hashed_asset_keeps_bytes_media_and_immutable_cache(tmp_path: Path) -> None:
    root = _build_root(tmp_path, installed=True)
    expected_media = guess_type(_ASSET_NAME)[0]
    assert expected_media is not None
    seen: set[str] = set()
    with _client(root) as client:
        for _ in range(2):
            response = client.get("/app/assets/" + _ASSET_NAME)
            assert response.status_code == 200
            assert response.content == _ASSET_BODY
            assert response.headers["content-type"].split(";", 1)[0] == expected_media
            seen.add(
                _assert_page_headers(
                    response, cache_control="public, max-age=31536000, immutable"
                )
            )
    assert len(seen) == 2


@pytest.mark.req("12:12-01")
@pytest.mark.req("12:12-02")
@pytest.mark.parametrize("installed", [True, False], ids=["installed-build", "empty-build"])
def test_ordinary_missing_hashed_asset_has_standard_error(tmp_path: Path, installed: bool) -> None:
    root = _build_root(tmp_path, installed=installed)
    seen: set[str] = set()
    with _client(root) as client:
        for _ in range(2):
            response = client.get("/app/assets/missing-AbCd1234.js")
            assert response.status_code == 404
            assert response.headers["content-type"] == "application/json"
            assert response.json() == {"error": {"code": "not_found", "message": "找不到该资源"}}
            assert str(root) not in response.text
            assert "retry-after" not in response.headers
            seen.add(_assert_page_headers(response, cache_control="no-store"))
    assert len(seen) == 2


@pytest.mark.req("12:12-01")
@pytest.mark.req("12:12-02")
@pytest.mark.parametrize("path", ["/app/", "/app/catalog", "/app/sql?tab=console"])
def test_ordinary_page_without_build_has_standard_error(tmp_path: Path, path: str) -> None:
    root = _build_root(tmp_path, installed=False)
    seen: set[str] = set()
    with _client(root) as client:
        for _ in range(2):
            response = client.get(path)
            assert response.status_code == 503
            assert response.headers["content-type"] == "application/json"
            assert response.json() == {
                "error": {
                    "code": "web_build_unavailable",
                    "message": "数据基座页面暂不可用",
                }
            }
            assert str(root) not in response.text
            assert "retry-after" not in response.headers
            seen.add(_assert_page_headers(response, cache_control="no-store"))
    assert len(seen) == 2


@pytest.mark.req("12:12-03")
def test_static_delivery_codes_match_documented_generic_table() -> None:
    documented = doc_error_codes()
    assert ERROR_STATUS == {code: status for code, (status, _) in documented.items()}
    assert conflicting_codes() == []
    assert documented["not_found"] == (404, "5.1")
    assert documented["web_build_unavailable"] == (503, "5.1")
