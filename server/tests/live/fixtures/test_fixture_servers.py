"""夹具服务挂到真监听上的行为(17 §5.5)。

按 Host 头拼下一页地址、延迟、挂起、gzip 原样下发、UDP 名字服务器。

全部只连 127.0.0.1,不需要依赖容器。
"""

from __future__ import annotations

import http.client
import json
import time
from urllib.parse import urlsplit

import pytest

from tests.fixtures import dns
from tests.fixtures.customer_system import APPROVED, PENDING, CustomerSystem
from tests.fixtures.httpkit import FixtureServer
from tests.fixtures.mock_apis import AuthPagingFixture, MesSystem

pytestmark = pytest.mark.live


def request(
    url: str, method: str = "GET", headers: dict[str, str] | None = None, timeout: float = 5
) -> tuple[int, dict[str, str], bytes]:
    parts = urlsplit(url)
    conn = http.client.HTTPConnection(parts.hostname or "127.0.0.1", parts.port, timeout=timeout)
    try:
        body = b"{}" if method == "POST" else None
        conn.request(method, f"{parts.path}?{parts.query}", body=body, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


def test_listens_on_loopback_and_next_url_uses_host() -> None:
    with FixtureServer(AuthPagingFixture()) as srv:
        assert srv.httpd.server_address[0] == "127.0.0.1"
        status, _, raw = request(f"{srv.url}/page/next_url/items?total=12")
        nxt = json.loads(raw)["next"]
        assert status == 200 and nxt.startswith(srv.url + "/page/next_url/items?")
        _, headers, _ = request(f"{srv.url}/page/link_header/items?total=12")
        assert headers["Link"].startswith(f"<{srv.url}/")


def test_slow_and_write_timeout_over_socket() -> None:
    fx = AuthPagingFixture()
    with FixtureServer(fx) as srv:
        started = time.monotonic()
        assert request(f"{srv.url}/errors/slow?seconds=0.4")[0] == 200
        assert time.monotonic() - started >= 0.4
        with pytest.raises(TimeoutError):
            request(f"{srv.url}/errors/write_timeout?key=w&hang=5", "POST", timeout=0.5)
        assert fx.hits("write_timeout:w") == 1
        started = time.monotonic()
    assert time.monotonic() - started < 3  # 关闭时放掉挂着的请求,不等满 5 秒


def test_gzip_bomb_sent_as_is() -> None:
    with FixtureServer(AuthPagingFixture()) as srv:
        _, headers, raw = request(f"{srv.url}/errors/gzip_bomb?bytes=3000000")
        assert headers["Content-Encoding"] == "gzip" and len(raw) < 30000
        _, headers, raw = request(f"{srv.url}/errors/not_json")
        assert headers["Content-Type"].startswith("text/html") and raw.startswith(b"<html>")


def test_mes_links_over_socket() -> None:
    mes = MesSystem()
    with FixtureServer(mes) as srv:
        auth = {"Authorization": f"Bearer {mes.creds.bearer}"}
        _, _, raw = request(f"{srv.url}/mes/api/v2/work-orders?limit=100", headers=auth)
        nxt = json.loads(raw)["links"]["next"]
        status, _, raw = request(nxt, headers=auth)
        assert status == 200 and json.loads(raw)["data"][0]["id"] == "MES-2026-00101"


def test_customer_system_slow_and_no_response() -> None:
    cs = CustomerSystem()
    cs.behave("slow_success", "SO-1001", seconds=0.4)
    cs.behave("no_response", "SO-1002", seconds=5)
    with FixtureServer(cs) as srv:
        started = time.monotonic()
        status, _, _ = request(f"{srv.url}/api/orders/SO-1001/approve", "POST")
        assert status == 200 and time.monotonic() - started >= 0.4
        assert cs.orders["SO-1001"].status == APPROVED
        with pytest.raises(TimeoutError):
            request(f"{srv.url}/api/orders/SO-1002/approve", "POST", timeout=0.5)
        assert cs.orders["SO-1002"].status == PENDING and cs.write_calls("SO-1002") == 1


def test_dns_server_rebinds() -> None:
    resolver = dns.RebindingResolver()
    resolver.rebind("api.vendor.test")
    with dns.DNSServer(resolver) as server:
        assert server.address[0] == "127.0.0.1"
        assert dns.query(server.address, "api.vendor.test") == dns.PUBLIC
        assert dns.query(server.address, "api.vendor.test", ident=2) == dns.PRIVATE
        assert dns.query(server.address, "unknown.test") is None
    assert resolver.count("api.vendor.test") == 2


def test_close_disconnects_hung_client_quickly() -> None:
    srv = FixtureServer(AuthPagingFixture())
    conn = http.client.HTTPConnection("127.0.0.1", srv.httpd.server_address[1], timeout=10)
    conn.request("POST", "/errors/write_timeout?hang=30", body=b"{}")
    time.sleep(0.2)
    started = time.monotonic()
    srv.close()
    with pytest.raises((http.client.RemoteDisconnected, ConnectionResetError)):
        conn.getresponse()
    conn.close()
    assert time.monotonic() - started < 5
