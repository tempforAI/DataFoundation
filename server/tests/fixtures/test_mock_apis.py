"""接口模拟服务与认证分页夹具自检(17 §5.5)。

夹具按《06》§5.3 的约定说话,后续包的 C-20–C-26 用例才有意义。

这里直接调 `handle()`(单元层禁网);真监听上的行为(延迟、挂起、gzip、按 Host 拼下一页)在
`tests/live/fixtures/test_fixture_servers.py`。
"""

from __future__ import annotations

import base64
import gzip
import json
import re
from typing import Any
from urllib.parse import urlsplit

import pytest

from tests.fixtures.httpkit import Request, Response
from tests.fixtures.mock_apis import AuthPagingFixture, EamSystem, ErpSystem, MesSystem, build
from tests.fixtures.mock_apis import auth as fa
from tests.fixtures.mock_apis.paging import BAD_PAGING, FOREIGN_BASE, PAGING_KINDS
from tests.support.clock import FrozenClock

BASE = "http://fixture.local"


def call(
    app: Any, method: str, target: str, headers: dict[str, str] | None = None, body: Any = None
) -> Response:
    if isinstance(body, str):
        body = body.encode()
    response: Response = app.handle(Request.build(method, target, headers, body, BASE))
    return response


def basic(user: str, password: str) -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


# ---------------------------------------------------------------- 五种认证(C-20)


def _good_headers(fx: AuthPagingFixture, kind: str) -> tuple[str, dict[str, str]]:
    c = fx.creds
    if kind == "api_key_header":
        return "", {fa.API_KEY_HEADER: c.api_key}
    if kind == "api_key_query":
        return f"?{fa.API_KEY_QUERY}={c.api_key}", {}
    if kind == "bearer":
        return "", {"Authorization": f"Bearer {c.bearer}"}
    if kind == "basic":
        return "", basic(fa.BASIC_USER, c.basic_password)
    if kind == "oauth2":
        form = (
            f"grant_type=client_credentials&client_id={c.client_id}&client_secret={c.client_secret}"
        )
        token = call(fx, "POST", "/oauth/token", body=form).json()["access_token"]
        return "", {"Authorization": f"Bearer {token}"}
    return "", {}


@pytest.mark.parametrize("kind", fa.AUTH_KINDS)
def test_each_auth_accepts_right_credentials_only(kind: str) -> None:
    fx = AuthPagingFixture()
    query, headers = _good_headers(fx, kind)
    ok = call(fx, "GET", f"/auth/{kind}/items{query}", headers)
    assert ok.status == 200 and ok.json()["auth"] == kind
    if kind != "none":
        denied = call(fx, "GET", f"/auth/{kind}/items")
        assert denied.status == 401 and "WWW-Authenticate" in denied.headers
        wrong = {"Authorization": "Bearer nope", fa.API_KEY_HEADER: "nope"}
        assert call(fx, "GET", f"/auth/{kind}/items?api_key=nope", wrong).status == 401


def test_credentials_are_fresh_per_instance() -> None:
    a, b = AuthPagingFixture().creds, AuthPagingFixture().creds
    assert a.api_key != b.api_key and a.client_secret != b.client_secret


def test_oauth_basic_client_auth_expiry_and_revoke() -> None:
    clock = FrozenClock()
    fx = AuthPagingFixture(clock, token_ttl_seconds=600)
    c = fx.creds
    resp = call(
        fx,
        "POST",
        "/oauth/token",
        basic(c.client_id, c.client_secret),
        "grant_type=client_credentials&scope=read",
    )
    doc = resp.json()
    assert (doc["token_type"], doc["expires_in"], doc["scope"]) == ("Bearer", 600, "read")
    bearer = {"Authorization": f"Bearer {doc['access_token']}"}
    assert call(fx, "GET", "/auth/oauth2/items", bearer).status == 200
    clock.advance(seconds=600)
    assert call(fx, "GET", "/auth/oauth2/items", bearer).status == 401  # 过期
    token = call(
        fx,
        "POST",
        "/oauth/token",
        basic(c.client_id, c.client_secret),
        "grant_type=client_credentials",
    ).json()["access_token"]
    fx.issuer.revoke_tokens()
    assert call(fx, "GET", "/auth/oauth2/items", {"Authorization": f"Bearer {token}"}).status == 401
    assert fx.issuer.issued == 2


def test_oauth_rejects_bad_client_and_grant() -> None:
    fx = AuthPagingFixture()
    assert call(fx, "POST", "/oauth/token", body="grant_type=password").status == 400
    bad = f"grant_type=client_credentials&client_id={fx.creds.client_id}&client_secret=x"
    assert call(fx, "POST", "/oauth/token", body=bad).status == 401
    assert call(fx, "GET", "/oauth/token").status == 405


def test_app_key_token_variant() -> None:
    fx = AuthPagingFixture()
    c = fx.creds
    doc = call(
        fx, "GET", f"/open/auth/token?appKey={c.client_id}&appSecret={c.client_secret}"
    ).json()
    assert doc["code"] == 0 and doc["data"]["expire"] == 3600
    assert fx.issuer.valid(doc["data"]["accessToken"])
    assert call(fx, "GET", "/open/auth/token?appKey=x&appSecret=y").json()["code"] == 40001


# ---------------------------------------------------------------- 六种分页(C-21)


def _crawl(
    fx: AuthPagingFixture, kind: str, total: int, method: str = "GET"
) -> tuple[list[int], int]:
    """照《06》§5.3 的「下一页怎么来、何时停」取全;返回取到的 id 与请求数。"""
    ids: list[int] = []
    path = f"/page/{kind}/items"
    state: dict[str, Any] = {"offset": 0, "page": 1, "cursor": None, "url": f"{path}?total={total}"}
    seen: set[str] = set()
    for n in range(1, 50):
        if kind == "none":
            rows = call(fx, "GET", f"{path}?total={total}").json()
            return [r["id"] for r in rows], n
        if kind in ("next_url", "link_header"):
            resp = call(fx, "GET", state["url"])
            rows = resp.json()["results"] if kind == "next_url" else resp.json()
            nxt = resp.json()["next"] if kind == "next_url" else _link(resp)
        else:
            params = {
                "offset": {"offset": state["offset"], "limit": 10},
                "page": {"page": state["page"], "size": 10},
                "cursor": {"limit": 10, **({"cursor": state["cursor"]} if state["cursor"] else {})},
            }[kind]
            if method == "POST":
                doc = call(fx, "POST", f"{path}?total={total}", body=params).json()
            else:
                qs = "&".join(f"{k}={v}" for k, v in params.items())
                doc = call(fx, "GET", f"{path}?total={total}&{qs}").json()
            rows = doc["data"]["list"] if kind == "page" else doc["items"]
        ids += [r["id"] for r in rows]
        if kind == "offset":
            state["offset"] += 10
            if len(rows) < 10 or len(ids) >= doc["total"]:
                return ids, n
        elif kind == "page":
            state["page"] += 1
            if len(rows) < 10 or state["page"] > doc["data"]["pages"]:
                return ids, n
        elif kind == "cursor":
            if not doc["next_cursor"]:
                return ids, n
            assert doc["next_cursor"] not in seen
            seen.add(doc["next_cursor"])
            state["cursor"] = doc["next_cursor"]
        else:
            if not nxt:
                return ids, n
            parts = urlsplit(nxt)
            assert f"{parts.scheme}://{parts.netloc}" == BASE
            state["url"] = f"{parts.path}?{parts.query}"
    raise AssertionError("分页没有停下来")


def _link(resp: Response) -> str | None:
    m = re.match(r'<([^>]+)>; rel="next"', resp.headers.get("Link", ""))
    return m.group(1) if m else None


@pytest.mark.parametrize("kind", PAGING_KINDS)
@pytest.mark.parametrize("total", [23, 20, 0])
def test_each_paging_yields_all_records_once(kind: str, total: int) -> None:
    fx = AuthPagingFixture()
    ids, requests = _crawl(fx, kind, total)
    assert ids == list(range(1, total + 1))
    # 「取全且不多取」:总数或总页数让偏移、页码在整页时也不必多问一页
    assert requests == (1 if kind == "none" else max(1, -(-total // 10)))


@pytest.mark.parametrize("kind", ["offset", "page", "cursor"])
def test_paging_params_in_body(kind: str) -> None:
    ids, _ = _crawl(AuthPagingFixture(), kind, 23, method="POST")
    assert ids == list(range(1, 24))


def test_bad_paging_variants() -> None:
    fx = AuthPagingFixture()
    assert set(BAD_PAGING) == {"cursor_loop", "next_url_foreign", "link_foreign"}
    first = call(fx, "GET", "/page/cursor_loop/items?limit=5").json()["next_cursor"]
    second = call(fx, "GET", f"/page/cursor_loop/items?limit=5&cursor={first}").json()[
        "next_cursor"
    ]
    third = call(fx, "GET", f"/page/cursor_loop/items?limit=5&cursor={second}").json()[
        "next_cursor"
    ]
    assert third == second  # 游标重复 → 连接器应判 pagination_loop
    nxt = call(fx, "GET", "/page/next_url_foreign/items").json()["next"]
    assert nxt.startswith(FOREIGN_BASE + "/")
    link = _link(call(fx, "GET", "/page/link_foreign/items"))
    assert link is not None and link.startswith(FOREIGN_BASE + "/")
    assert call(fx, "GET", "/page/offset/items?offset=x").status == 400
    assert call(fx, "GET", "/page/zigzag/items").status == 404


# ---------------------------------------------------------------- C-22–C-24 与回显


def test_business_error_envelope() -> None:
    fx = AuthPagingFixture()
    bad = call(fx, "GET", "/errors/business")
    assert bad.status == 200 and bad.json()["code"] == 1 and bad.json()["msg"]
    assert call(fx, "GET", "/errors/business_ok").json()["code"] == 0


def test_retry_after_then_success_counts_attempts() -> None:
    fx = AuthPagingFixture()
    url = "/errors/retry_after?key=a&times=2&seconds=3"
    first, second, third = (call(fx, "GET", url) for _ in range(3))
    assert (first.status, second.status, third.status) == (429, 429, 200)
    assert first.headers["Retry-After"] == "3" and third.json()["attempt"] == 3
    assert fx.hits("retry_after:a") == 3
    assert call(fx, "GET", "/errors/retry_after?key=b&status=503").status == 503


def test_write_timeout_hangs_and_counts() -> None:
    fx = AuthPagingFixture()
    resp = call(fx, "POST", "/errors/write_timeout?key=w&hang=12", body={"x": 1})
    assert resp.hang == 12 and fx.hits("write_timeout:w") == 1


def test_huge_and_gzip_bomb_bodies() -> None:
    fx = AuthPagingFixture()
    huge = call(fx, "GET", "/errors/huge?bytes=2000000")
    assert len(huge.body) == 2_000_000 and json.loads(huge.body)["pad"]
    bomb = call(fx, "GET", "/errors/gzip_bomb?bytes=3000000")
    assert bomb.headers["Content-Encoding"] == "gzip"
    raw = gzip.decompress(bomb.body)
    assert len(raw) == 3_000_000 and len(raw) / len(bomb.body) > 100
    assert len(raw) < 10 * 1024 * 1024  # 解压后不超过缺省 max_bytes:只触发「压缩比」这一条


def test_not_json_status_slow_and_echo() -> None:
    fx = AuthPagingFixture()
    assert call(fx, "GET", "/errors/not_json").content_type == "text/html; charset=utf-8"
    assert call(fx, "GET", "/errors/status/502").status == 502
    assert call(fx, "GET", "/errors/slow?seconds=2.5").delay == 2.5
    echo = call(
        fx, "POST", "/echo?a=1", {"Authorization": "Bearer s3cr", "X-T": "v"}, {"k": None}
    ).json()
    assert echo["query"] == {"a": "1"} and echo["body"] == {"k": None} and echo["has_authorization"]
    assert "s3cr" not in json.dumps(echo) and echo["headers"]["x-t"] == "v"
    assert [e.path for e in fx.log.entries][-1] == "/echo"
    assert fx.log.entries[-1].auth_scheme == "Bearer"


# ---------------------------------------------------------------- 三个模拟系统(《10》§5.1)


@pytest.mark.parametrize("key", ["eam", "erp", "mes"])
def test_docs_served_without_auth_and_paths_exist(key: str) -> None:
    system = build(key)
    spec = call(system, "GET", "/openapi.json").json()
    guide = call(system, "GET", "/docs/guide.md")
    assert guide.content_type is not None and guide.content_type.startswith("text/markdown")
    assert len(guide.body.decode()) > 200
    served = {pattern for _, pattern, _, _ in system.routes}
    assert set(spec["paths"]) == served  # 文档与实际端点一一对应


def test_eam_api_key_and_page_paging() -> None:
    eam = EamSystem()
    assert call(eam, "GET", "/api/v1/devices").json()["code"] == 401001
    key = {"X-EAM-Key": eam.creds.api_key}
    codes: list[str] = []
    page = 1
    while True:
        data = call(eam, "GET", f"/api/v1/devices?pageNo={page}&pageSize=50", key).json()["data"]
        codes += [d["deviceCode"] for d in data["records"]]
        if page >= data["pages"]:
            break
        page += 1
    assert codes == [f"EQ-{i:04d}" for i in range(1, 121)]
    one = call(eam, "GET", "/api/v1/devices/EQ-0007", key).json()
    assert one["data"]["deviceCode"] == "EQ-0007"
    assert call(eam, "GET", "/api/v1/devices/EQ-9999", key).json()["code"] == 404001
    assert len(call(eam, "GET", "/api/v1/fault-codes", key).json()["data"]) == 8


def test_erp_app_key_offset_and_cursor() -> None:
    erp = ErpSystem()
    c = erp.creds
    token = call(erp, "GET", f"/open/auth/token?appKey={c.client_id}&appSecret={c.client_secret}")
    hdr = {"X-Access-Token": token.json()["data"]["accessToken"]}
    assert (
        call(
            erp, "GET", "/open/v2/parts", {"Authorization": "Bearer " + hdr["X-Access-Token"]}
        ).status
        == 401
    )
    first = call(erp, "GET", "/open/v2/parts?offset=150&limit=200", hdr).json()
    assert first["totalCount"] == 160 and len(first["rows"]) == 10
    assert first["rows"][0]["part_no"].count("-") == 1
    moves, cursor = [], ""
    while True:
        doc = call(erp, "GET", f"/open/v2/stock-moves?size=150&cursor={cursor}", hdr).json()
        moves += doc["items"]
        cursor = doc["nextCursor"]
        if not cursor:
            break
    assert [m["move_id"] for m in moves] == [f"MV{i:06d}" for i in range(1, 401)]
    recent = call(
        erp, "GET", "/open/v2/stock-moves?since=2026-11-01T00:00:00%2B08:00&size=200", hdr
    )
    assert recent.json()["items"] and all(
        m["moved_at"] >= "2026-11-01" for m in recent.json()["items"]
    )
    assert len(call(erp, "GET", "/open/v2/suppliers", hdr).json()) == 8


def test_mes_bearer_next_url_and_basic_link_header() -> None:
    mes = MesSystem()
    bearer = {"Authorization": f"Bearer {mes.creds.bearer}"}
    assert call(mes, "GET", "/mes/api/v2/work-orders").status == 401
    assert (
        call(
            mes, "GET", "/mes/api/v2/work-orders", basic(mes.BASIC_USER, mes.creds.basic_password)
        ).status
        == 401
    )
    ids, url = [], "/mes/api/v2/work-orders?limit=100"
    while url:
        doc = call(mes, "GET", url, bearer).json()
        ids += [o["id"] for o in doc["data"]]
        nxt = doc["links"]["next"]
        url = nxt.removeprefix(BASE) if nxt else ""
    assert len(ids) == 300 and len(set(ids)) == 300
    legacy = basic(mes.BASIC_USER, mes.creds.basic_password)
    rows, url = [], "/mes/legacy/output-reports?per_page=40"
    while url:
        resp = call(mes, "GET", url, legacy)
        rows += resp.json()
        link = _link(resp)
        url = link.removeprefix(BASE) if link else ""
    assert (
        len(rows) == 90
        and call(mes, "GET", url or "/mes/legacy/output-reports", bearer).status == 401
    )


def test_systems_are_deterministic() -> None:
    a, b = ErpSystem(), ErpSystem()
    assert a.parts == b.parts and a.moves == b.moves
    assert EamSystem().devices == EamSystem().devices
