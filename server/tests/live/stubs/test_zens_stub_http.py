"""样例主程序桩挂到真 HTTP 监听上的行为(17 §5.1;17:17-08)。

单元测试禁网,所以「控制接口只听回环」「API 监听上没有 /_stub」「超时故障真的不回应」这几条
只能在 live 层用真套接字验证。全部只连 127.0.0.1,不需要依赖容器。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any

import pytest

from tests.stubs.zens_stub import StubConfig, ZensStub, default_seed
from tests.stubs.zens_stub.server import StubServer, serve
from tests.support.clock import SystemClock

pytestmark = [pytest.mark.live, pytest.mark.req("17:17-08")]

SERVER_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))


@pytest.fixture
def server() -> Iterator[StubServer]:
    stub = ZensStub(SystemClock(), StubConfig())
    stub.load(default_seed())
    srv = serve(stub)
    try:
        yield srv
    finally:
        srv.close()


def fetch(url: str, method: str = "GET", body: Any = None, timeout: float = 5) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)  # noqa: S310 - 本机回环
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as err:
        raw = err.read()
        return err.code, json.loads(raw) if raw else None


def test_control_listener_is_loopback_only(server: StubServer) -> None:
    assert server.control.server_address[0] == "127.0.0.1"
    with pytest.raises(ValueError, match="127.0.0.1"):
        serve(server.stub, control_host="0.0.0.0")  # noqa: S104 - 反例:必须被拒


def test_api_has_no_control_paths(server: StubServer) -> None:
    status, body = fetch(server.api_url + "/_stub/state")
    assert status == 404 and body["error"]["code"] == "not_found"
    status, body = fetch(server.control_url + "/_stub/state")
    assert status == 200 and len(body["tenants"]) == 2


def test_jwks_roundtrip_over_http(server: StubServer) -> None:
    status, body = fetch(server.api_url + "/api/v1/oauth/jwks")
    assert status == 200 and body["keys"][0]["kty"] == "OKP"


def test_timeout_fault_leaves_client_without_answer(server: StubServer) -> None:
    status, _ = fetch(
        server.control_url + "/_stub/faults",
        "POST",
        {"route": "jwks", "kind": "timeout", "seconds": 3, "remaining": 1},
    )
    assert status == 201
    with pytest.raises((TimeoutError, socket.timeout, urllib.error.URLError)):
        fetch(server.api_url + "/api/v1/oauth/jwks", timeout=1)
    status, body = fetch(server.control_url + "/_stub/requests")
    assert [e["route"] for e in body["items"]][-1] == "jwks"


def test_status_fault_over_http(server: StubServer) -> None:
    fetch(
        server.control_url + "/_stub/faults",
        "POST",
        {"route": "jwks", "kind": "status", "status": 503, "remaining": 1},
    )
    status, body = fetch(server.api_url + "/api/v1/oauth/jwks")
    assert status == 503 and body["error"]["code"] == "service_unavailable"
    assert fetch(server.api_url + "/api/v1/oauth/jwks")[0] == 200


def test_module_entrypoint_serves_and_prints_urls() -> None:
    cmd = [sys.executable, "-m", "tests.stubs.zens_stub", "--api-port", "0", "--control-port", "0"]
    with subprocess.Popen(cmd, cwd=SERVER_DIR, stdout=subprocess.PIPE, text=True) as proc:
        try:
            assert proc.stdout is not None
            urls = json.loads(proc.stdout.readline())
            assert urls["control"].startswith("http://127.0.0.1:")
            status, body = fetch(urls["control"] + "/_stub/state")
            names = {t["name"] for t in body["tenants"]}
            assert status == 200 and names == {"测试租户一", "测试租户二"}
        finally:
            proc.terminate()
            proc.wait(timeout=10)
