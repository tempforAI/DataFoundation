"""DNS 重绑定夹具(06:C-47)与客户系统写回桩(11:11-21、11-22)的自检(17 §5.5)。

单元层只测报文编解码与状态机;UDP 监听、真 HTTP 的延迟与挂起在 tests/live/fixtures/。
"""

from __future__ import annotations

import ipaddress
import socket
import struct

import pytest

from tests.fixtures import dns
from tests.fixtures.customer_system import (
    APPROVED,
    CLOSED,
    NO_RESPONSE_SECONDS,
    PENDING,
    SLOW_SUCCESS_SECONDS,
    CustomerSystem,
)
from tests.fixtures.httpkit import Request, Response

# ---------------------------------------------------------------- DNS


def test_rebinding_sequence_public_then_private() -> None:
    r = dns.RebindingResolver()
    r.rebind("api.vendor.test")
    first, second, third = (r.resolve("API.vendor.test.") for _ in range(3))
    assert first is not None and second is not None
    assert ipaddress.ip_address(first).is_global
    assert ipaddress.ip_address(second).is_private and third == second
    assert r.count("api.vendor.test") == 3 and r.queries == ["api.vendor.test"] * 3


def test_getaddrinfo_stand_in() -> None:
    r = dns.RebindingResolver()
    r.rebind("api.vendor.test")
    family, kind, _, _, addr = r.getaddrinfo("api.vendor.test", 443)[0]
    assert (family, kind, addr) == (socket.AF_INET, socket.SOCK_STREAM, (dns.PUBLIC, 443))
    assert r.getaddrinfo("api.vendor.test", "80")[0][4] == (dns.PRIVATE, 80)
    assert r.getaddrinfo("10.1.2.3", 5432)[0][4] == ("10.1.2.3", 5432)  # 字面地址不计数
    assert r.count("api.vendor.test") == 2
    with pytest.raises(socket.gaierror):
        r.getaddrinfo("unknown.test", 80)
    with pytest.raises(ValueError):
        r.set("x.test", "not-an-ip")


def _query(name: str, qtype: int = 1, ident: int = 7) -> bytes:
    qname = b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\0"
    return struct.pack("!HHHHHH", ident, 0x0100, 1, 0, 0, 0) + qname + struct.pack("!HH", qtype, 1)


def test_wire_answers() -> None:
    r = dns.RebindingResolver()
    r.rebind("api.vendor.test")
    reply = dns.answer(_query("api.vendor.test"), r)
    assert struct.unpack("!H", reply[:2])[0] == 7
    assert dns.parse_reply(reply) == dns.PUBLIC
    assert dns.parse_reply(dns.answer(_query("api.vendor.test"), r)) == dns.PRIVATE
    aaaa = dns.answer(_query("api.vendor.test", qtype=28), r)
    assert dns.parse_reply(aaaa) is None and struct.unpack("!H", aaaa[2:4])[0] & 0xF == 0
    nx = dns.answer(_query("nope.test"), r)
    assert struct.unpack("!H", nx[2:4])[0] & 0xF == 3


# ---------------------------------------------------------------- 客户系统写回桩


def call(cs: CustomerSystem, method: str, path: str, key: str | None = None) -> Response:
    headers = {"Idempotency-Key": key} if key else {}
    return cs.handle(Request.build(method, path, headers, {} if method == "POST" else None))


def test_presets_match_11_22() -> None:
    assert (SLOW_SUCCESS_SECONDS, NO_RESPONSE_SECONDS) == (15.0, 40.0)


def test_normal_write_and_state_conflict() -> None:
    cs = CustomerSystem()
    assert call(cs, "GET", "/api/orders/SO-1001").json()["status"] == PENDING
    ok = call(cs, "POST", "/api/orders/SO-1001/approve")
    assert ok.status == 200 and ok.json()["order"]["status"] == APPROVED
    again = call(cs, "POST", "/api/orders/SO-1001/approve")
    assert again.status == 409 and again.json()["error"]["code"] == "state_conflict"
    assert call(cs, "POST", "/api/orders/SO-1001/close").json()["order"]["status"] == CLOSED
    assert cs.write_calls("SO-1001") == 3
    assert call(cs, "GET", "/api/orders/SO-9999").status == 404
    assert call(cs, "DELETE", "/api/orders/SO-1001").status == 404


def test_idempotency_key_replays_without_effect() -> None:
    cs = CustomerSystem()
    first = call(cs, "POST", "/api/orders/SO-1002/approve", key="run-1")
    second = call(cs, "POST", "/api/orders/SO-1002/approve", key="run-1")
    assert first.status == second.status == 200 and first.body == second.body
    assert cs.orders["SO-1002"].version == 2  # 只生效一次
    assert cs.write_calls("SO-1002") == 2


def test_changed_after_preview() -> None:
    cs = CustomerSystem()
    preview = call(cs, "GET", "/api/orders/SO-1003").json()
    cs.change_status("SO-1003", CLOSED)
    assert preview["status"] == PENDING
    assert call(cs, "POST", "/api/orders/SO-1003/approve").status == 409
    cs.mutate_after_read("SO-1004", CLOSED)
    assert call(cs, "GET", "/api/orders/SO-1004").json()["status"] == PENDING  # 读到的是旧值
    assert call(cs, "GET", "/api/orders/SO-1004").json()["status"] == CLOSED
    assert cs.orders["SO-1004"].history[-1]["by"] == "他人"


def test_slow_success_delays_and_no_response_hangs_without_effect() -> None:
    cs = CustomerSystem()
    cs.behave("slow_success", "SO-1005")
    slow = call(cs, "POST", "/api/orders/SO-1005/approve", key="k5")
    assert slow.delay == SLOW_SUCCESS_SECONDS and slow.status == 200
    assert cs.orders["SO-1005"].status == APPROVED
    assert call(cs, "POST", "/api/orders/SO-1005/approve", key="k5").delay == 0  # 重放不再慢
    cs.behave("no_response", "SO-1006", seconds=3)
    hung = call(cs, "POST", "/api/orders/SO-1006/approve")
    assert hung.hang == 3 and cs.orders["SO-1006"].status == PENDING
    assert cs.write_calls("SO-1006") == 1
    cs.behave("no_response")
    assert call(cs, "POST", "/api/orders/SO-1007/approve").hang == NO_RESPONSE_SECONDS
    with pytest.raises(ValueError):
        cs.behave("explode")
