"""故障代理真套接字行为(《16》§6.5):每种模式的表现、计数与在途峰值、down 的真拒绝连接、
目标不可达时断开而不编造错误页、不改转发内容。全部只连 127.0.0.1。"""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from tests.drill.test_faultproxy_modes import fp

pytestmark = pytest.mark.live


class Echo(BaseHTTPRequestHandler):
    """上游:把收到的方法、路径、头与体原样回给调用方。"""

    protocol_version = "HTTP/1.1"

    def _serve(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode() if length else ""
        doc = {
            "method": self.command,
            "path": self.path,
            "body": body,
            "auth": self.headers.get("Authorization"),
        }
        raw = json.dumps(doc).encode()
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Upstream", "echo")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = _serve

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


@pytest.fixture
def proxy() -> Iterator[Any]:
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
    upstream.daemon_threads = True
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    px = fp.FaultProxy(f"http://127.0.0.1:{upstream.server_address[1]}", ("127.0.0.1", 0))
    try:
        yield px
    finally:
        px.close()
        upstream.shutdown()
        upstream.server_close()


def call(
    port: int, method: str = "POST", path: str = "/mcp", body: bytes = b"", timeout: float = 5
) -> http.client.HTTPResponse:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, body or None, {"Authorization": "Bearer t0k"})
        resp = conn.getresponse()
        resp.read()
        return resp
    finally:
        conn.close()


def control(px: Any, path: str, body: Any = None) -> Any:
    port = int(px.control_url.rsplit(":", 1)[1])
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    data = None if body is None else json.dumps(body).encode()
    conn.request("POST" if body is not None else "GET", path, data)
    resp = conn.getresponse()
    doc = json.loads(resp.read())
    conn.close()
    return resp.status, doc


def body_of(port: int, payload: bytes) -> tuple[int, bytes, dict[str, str]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("POST", "/mcp?x=1", payload, {"Authorization": "Bearer t0k"})
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    return resp.status, raw, dict(resp.getheaders())


def test_normal_forwards_unchanged(proxy: Any) -> None:
    payload = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/list"}).encode()
    status, raw, headers = body_of(proxy.port, payload)
    doc = json.loads(raw)
    assert status == 201 and headers["X-Upstream"] == "echo"
    assert doc == {
        "method": "POST",
        "path": "/mcp?x=1",
        "body": payload.decode(),
        "auth": "Bearer t0k",
    }


def test_control_is_loopback_and_counts_per_mode(proxy: Any) -> None:
    assert proxy.control_url.startswith("http://127.0.0.1:")
    call(proxy.port)
    assert control(proxy, "/_proxy/mode", {"mode": "err500"})[0] == 200
    assert call(proxy.port).status == 500
    status, stats = control(proxy, "/_proxy/stats")
    assert stats["counts"] == {"normal": 1, "err500": 1} and stats["inflight"] == 0
    assert control(proxy, "/_proxy/mode", {"mode": "bogus"})[0] == 400


@pytest.mark.parametrize(
    ("mode", "status"),
    [("err500", 500), ("unauth", 401), ("redirect", 302), ("huge", 200)],
)
def test_fixed_reply_modes(proxy: Any, mode: str, status: int) -> None:
    control(proxy, "/_proxy/mode", {"mode": mode})
    got, raw, headers = body_of(proxy.port, b"{}")
    assert got == status
    if mode == "redirect":
        assert headers["Location"].startswith("http://10.")
    if mode == "huge":
        assert len(raw) >= 2 * 1024 * 1024


def test_garbage_rotates_four_kinds(proxy: Any) -> None:
    control(proxy, "/_proxy/mode", {"mode": "garbage"})
    payload = json.dumps({"jsonrpc": "2.0", "id": 42, "method": "tools/call"}).encode()
    bodies = [body_of(proxy.port, payload)[1] for _ in range(4)]
    assert bodies[0] == b"this is not json"
    assert json.loads(bodies[1])["id"] == "faultproxy-wrong-id"
    assert bodies[2].startswith(b"<html>")
    assert json.loads(bodies[3]) == {"jsonrpc": "2.0", "id": 42}


def test_flaky_50_alternates(proxy: Any) -> None:
    control(proxy, "/_proxy/mode", {"mode": "flaky:50"})
    codes = [call(proxy.port).status for _ in range(6)]
    assert codes == [201, 500, 201, 500, 201, 500]


def test_slow_counts_inflight_peak(proxy: Any) -> None:
    control(proxy, "/_proxy/mode", {"mode": "slow:1"})
    threads = [threading.Thread(target=call, args=(proxy.port,)) for _ in range(5)]
    start = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert time.monotonic() - start >= 1
    stats = control(proxy, "/_proxy/stats")[1]
    assert stats["inflight_peak"] == 5 and stats["inflight"] == 0


def test_blackhole_never_answers(proxy: Any) -> None:
    control(proxy, "/_proxy/mode", {"mode": "blackhole"})
    with pytest.raises((TimeoutError, socket.timeout)):
        call(proxy.port, timeout=1)


def test_down_refuses_connections_and_recovers(proxy: Any) -> None:
    control(proxy, "/_proxy/mode", {"mode": "down"})
    with pytest.raises(ConnectionRefusedError):
        call(proxy.port)
    assert control(proxy, "/_proxy/stats")[1]["counts"].get("down", 0) == 0  # 一个请求都没收到
    control(proxy, "/_proxy/mode", {"mode": "normal"})
    assert call(proxy.port).status == 201


def test_unreachable_target_drops_connection_without_error_page() -> None:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    dead_port = probe.getsockname()[1]
    probe.close()  # 端口上没有监听:目标不可达
    px = fp.FaultProxy(f"http://127.0.0.1:{dead_port}", ("127.0.0.1", 0))
    try:
        with pytest.raises((ConnectionResetError, http.client.RemoteDisconnected)):
            call(px.port)
    finally:
        px.close()
