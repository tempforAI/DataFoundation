"""13-05: serve this checkout's real production build through the original app.

This is an explicit CI-only node, not a default test_* module: the original
production build must already exist at web/dist. Only its actual local assets
and ordinary application URLs are read. No server, socket, database, browser,
authentication flow, or product mutation is involved. This does not test a
container image or the whole G1-05 gate.
"""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from mimetypes import guess_type
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

import httpx
import pytest

from datafoundation.api.app import create_app
from datafoundation.config import Role, load_settings
from datafoundation.store import Database
from tests.support.apptest import Client, NoDatabase, StaticReadiness
from tests.support.env import base_env

_ASSET_PREFIX = "/app/assets/"
_ASSET_NAME = re.compile(
    r"[A-Za-z0-9_.-]+-[A-Za-z0-9_-]{8,}\.(?:js|css|svg|png|jpg|jpeg|webp|woff2?|ico)"
)
_IMMUTABLE = "public, max-age=31536000, immutable"


def _require(condition: bool, message: str) -> None:
    # Do not put generated bundle contents into assertion explanations.
    if not condition:
        pytest.fail(message, pytrace=False)


class _BuildReferences(HTMLParser):
    """Collect only the actual generated HTML's local build references."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.modules: set[str] = set()
        self.stylesheets: set[str] = set()
        self.preloads: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "script":
            _require((values.get("type") or "").lower() == "module", "non-module build script")
            source = values.get("src")
            if source is None:
                pytest.fail("generated module entry is missing its local URL", pytrace=False)
            self.modules.add(source)
        elif tag == "link":
            kinds = (values.get("rel") or "").lower().split()
            if "stylesheet" not in kinds and "modulepreload" not in kinds:
                return
            target = values.get("href")
            if target is None:
                pytest.fail("generated build link is missing its local URL", pytrace=False)
            if "stylesheet" in kinds:
                self.stylesheets.add(target)
            if "modulepreload" in kinds:
                self.preloads.add(target)


def _local_asset_name(url: str, assets: dict[str, bytes]) -> str:
    parsed = urlsplit(url)
    _require(
        not parsed.scheme and not parsed.netloc and not parsed.query and not parsed.fragment,
        "generated build reference is not a plain local asset URL",
    )
    _require(parsed.path.startswith(_ASSET_PREFIX), "generated reference is outside app assets")
    name = parsed.path.removeprefix(_ASSET_PREFIX)
    _require(name in assets, "generated HTML refers to an asset absent from this build")
    return name


def _same_bytes(response: httpx.Response, expected: bytes) -> None:
    _require(response.content == expected, "served bytes differ from this production build")
    _require(
        response.headers.get_list("content-length") == [str(len(expected))],
        "served content length differs from this production build",
    )


@pytest.mark.req("13:13-05")
def test_serves_the_current_production_build() -> None:
    root = Path(__file__).resolve().parents[3] / "web" / "dist"
    _require(root.is_dir() and not root.is_symlink(), "the current production build is absent")
    _require(
        {path.name for path in root.iterdir()} == {"assets", "index.html"},
        "the production build has an unaccounted top-level output",
    )
    index_path = root / "index.html"
    asset_root = root / "assets"
    _require(
        index_path.is_file() and not index_path.is_symlink(),
        "the production index is not an owned regular file",
    )
    _require(
        asset_root.is_dir() and not asset_root.is_symlink(),
        "the production asset directory is not an owned local directory",
    )
    index = index_path.read_bytes()
    _require(bool(index), "the production index is empty")
    asset_files = sorted(asset_root.iterdir())
    _require(bool(asset_files), "the production asset set is empty")
    _require(
        all(
            path.is_file()
            and not path.is_symlink()
            and _ASSET_NAME.fullmatch(path.name) is not None
            for path in asset_files
        ),
        "the production asset set includes an unaccounted delivery shape",
    )
    assets = {path.name: path.read_bytes() for path in asset_files}
    _require(all(assets.values()), "the production asset set includes an empty asset")
    references = _BuildReferences()
    references.feed(index.decode("utf-8"))
    references.close()
    _require(bool(references.modules), "the production HTML has no module entry")
    for url in references.modules | references.preloads:
        _require(
            _local_asset_name(url, assets).endswith(".js"),
            "a generated JavaScript reference is not a current JavaScript asset",
        )
    for url in references.stylesheets:
        _require(
            _local_asset_name(url, assets).endswith(".css"),
            "a generated stylesheet reference is not a current CSS asset",
        )
    referenced = references.modules | references.stylesheets | references.preloads
    settings = load_settings(base_env(), Role.SERVER)
    app = create_app(settings, cast(Database, NoDatabase()), StaticReadiness(), web_root=root)
    get_count = 0
    client = Client(app)
    try:
        redirect = client.get("/", follow_redirects=False)
        get_count += 1
        _require(redirect.status_code == 302, "the root did not return its original redirect")
        _require(
            redirect.headers.get_list("location") == ["/app/"],
            "the root did not redirect to the application base",
        )
        _require(
            redirect.headers.get_list("cache-control") == ["no-store"],
            "the root redirect did not retain no-store",
        )
        for path in ("/app/", "/app/catalog"):
            response = client.get(path, follow_redirects=False)
            get_count += 1
            _require(response.status_code == 200, "a normal application page was not served")
            _same_bytes(response, index)
            _require(
                response.headers.get_list("content-type") == ["text/html; charset=utf-8"],
                "a normal application page did not retain HTML media",
            )
            _require(
                response.headers.get_list("cache-control") == ["no-store"],
                "a normal application page did not retain no-store",
            )
        for name, expected in assets.items():
            response = client.get(_ASSET_PREFIX + name, follow_redirects=False)
            get_count += 1
            _require(response.status_code == 200, "a current production asset was not served")
            _same_bytes(response, expected)
            _require(
                response.headers.get_list("cache-control") == [_IMMUTABLE],
                "a current production asset did not retain one-year immutable caching",
            )
            media = guess_type(name)[0]
            _require(media is not None, "a current production asset has no known media type")
            _require(
                response.headers["content-type"].split(";", 1)[0] == media,
                "a current production asset did not retain its original media type",
            )
    finally:
        client.close()
    _require(get_count == len(assets) + 3, "the ordinary GET count does not match this build")
    _require(index_path.read_bytes() == index, "the production index changed during delivery")
    _require(
        {path.name for path in asset_root.iterdir()} == set(assets),
        "the production asset set changed during delivery",
    )
    _require(
        all((asset_root / name).read_bytes() == content for name, content in assets.items()),
        "the production asset bytes changed during delivery",
    )
    print(
        "C40_SPA_DELIVERY "
        + json.dumps(
            {
                "asset_count": len(assets),
                "asset_bytes": sum(map(len, assets.values())),
                "index_bytes": len(index),
                "get_count": get_count,
                "html_reference_count": len(referenced),
                "module_entries": len(references.modules),
                "stylesheet_entries": len(references.stylesheets),
                "preload_entries": len(references.preloads),
            },
            sort_keys=True,
        )
    )
