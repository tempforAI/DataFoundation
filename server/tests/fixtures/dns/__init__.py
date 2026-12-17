"""DNS 重绑定夹具(`06:C-47`;17 §5.5)。

「第一次解析给公网地址、第二次给内网地址」:外呼防护若在判定后再解析一次去连接,就会连到内网。
两种用法:

- `RebindingResolver.getaddrinfo`:与 `socket.getaddrinfo` 同签名,用例 monkeypatch 进被测模块;
- `DNSServer`:挂在 127.0.0.1 的 UDP 小服务器(RFC 1035 的 A 记录查询),
  给自带解析器、能指定名字服务器的组件用。

两者共用一张「名字 → 依次给出的地址」表,记录每次查询,最后一个地址之后一直重复最后一个。
缺省的公网地址只是一个「全球可路由」的地址值,用例不该真的连过去:断言连接目标时请在传输层截住。
"""

from __future__ import annotations

import ipaddress
import socket
import struct
import threading
from typing import Any

PUBLIC = "93.184.215.14"  # 全球可路由地址(按 ipaddress.is_global 判定),只作「判定时的公网地址」
PRIVATE = "10.0.0.5"  # RFC 1918 内网地址
LOOPBACK = "127.0.0.1"


class RebindingResolver:
    def __init__(self) -> None:
        self._answers: dict[str, list[str]] = {}
        self._served: dict[str, int] = {}
        self._lock = threading.Lock()
        self.queries: list[str] = []

    def set(self, name: str, *addresses: str) -> None:
        for a in addresses:
            ipaddress.ip_address(a)  # 写错地址立刻报错,不留到用例里才发现
        with self._lock:
            self._answers[name.lower().rstrip(".")] = list(addresses)
            self._served[name.lower().rstrip(".")] = 0

    def rebind(self, name: str, first: str = PUBLIC, then: str = PRIVATE) -> None:
        """C-47 的标准剧本:第一次公网,之后都是内网。"""
        self.set(name, first, then)

    def resolve(self, name: str) -> str | None:
        key = name.lower().rstrip(".")
        with self._lock:
            self.queries.append(key)
            answers = self._answers.get(key)
            if not answers:
                return None
            n = self._served[key]
            self._served[key] = n + 1
            return answers[min(n, len(answers) - 1)]

    def knows(self, name: str) -> bool:
        with self._lock:
            return name.lower().rstrip(".") in self._answers

    def count(self, name: str) -> int:
        with self._lock:
            return self._served.get(name.lower().rstrip("."), 0)

    def getaddrinfo(
        self, host: str, port: Any, family: int = 0, type: int = 0, proto: int = 0, flags: int = 0
    ) -> list[tuple[Any, ...]]:
        """`socket.getaddrinfo` 的替身:只给 IPv4;名字不在表里抛 `socket.gaierror`。"""
        try:
            ipaddress.ip_address(host)
            address: str | None = host  # 字面地址不经解析,也不计数
        except ValueError:
            address = self.resolve(host)
        if address is None:
            raise socket.gaierror(socket.EAI_NONAME, f"夹具 DNS 里没有 {host}")
        sock_type = type or socket.SOCK_STREAM
        return [(socket.AF_INET, sock_type, proto or 6, "", (address, int(port or 0)))]


# ---------------------------------------------------------------- UDP 名字服务器


def _qname(packet: bytes, offset: int) -> tuple[str, int]:
    labels: list[str] = []
    while True:
        length = packet[offset]
        offset += 1
        if length == 0:
            return ".".join(labels), offset
        if length & 0xC0:
            raise ValueError("查询里不该有压缩指针")
        labels.append(packet[offset : offset + length].decode("ascii"))
        offset += length


def answer(packet: bytes, resolver: RebindingResolver) -> bytes:
    """查询报文 → 应答报文:A 记录按表回答(TTL 0,免得被缓存);别的类型回空;不认识的名字 NXDOMAIN。"""
    ident, _flags, qdcount = struct.unpack("!HHH", packet[:6])
    if qdcount != 1:
        return struct.pack("!HHHHHH", ident, 0x8181, 0, 0, 0, 0)  # FORMERR 不细分,回 SERVFAIL 式
    name, end = _qname(packet, 12)
    qtype, qclass = struct.unpack("!HH", packet[end : end + 4])
    question = packet[12 : end + 4]
    known = resolver.knows(name)
    address = resolver.resolve(name) if qtype == 1 and qclass == 1 else None
    rcode = 0 if known else 3
    header = struct.pack("!HHHHHH", ident, 0x8180 | rcode, 1, 1 if address else 0, 0, 0)
    if not address:
        return header + question
    rr = struct.pack("!HHHLH", 0xC00C, 1, 1, 0, 4) + socket.inet_aton(address)
    return header + question + rr


class DNSServer:
    def __init__(self, resolver: RebindingResolver, port: int = 0) -> None:
        self.resolver = resolver
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((LOOPBACK, port))
        self.sock.settimeout(0.2)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    @property
    def address(self) -> tuple[str, int]:
        host, port = self.sock.getsockname()[:2]
        return str(host), int(port)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                packet, peer = self.sock.recvfrom(512)
            except TimeoutError:
                continue
            except OSError:
                return
            try:
                self.sock.sendto(answer(packet, self.resolver), peer)
            except (ValueError, struct.error, IndexError, UnicodeDecodeError):
                continue  # 坏报文直接丢弃

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)
        self.sock.close()

    def __enter__(self) -> DNSServer:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def query(
    server: tuple[str, int], name: str, ident: int = 0x1234, timeout: float = 2.0
) -> str | None:
    """最小的 A 记录查询客户端(给用例与自检用):返回第一个地址,没有就 None。"""
    qname = (
        b"".join(bytes([len(p)]) + p.encode("ascii") for p in name.rstrip(".").split(".")) + b"\0"
    )
    packet = struct.pack("!HHHHHH", ident, 0x0100, 1, 0, 0, 0) + qname + struct.pack("!HH", 1, 1)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.sendto(packet, server)
        reply, _ = sock.recvfrom(512)
    return parse_reply(reply)


def parse_reply(reply: bytes) -> str | None:
    _ident, flags, _qd, ancount = struct.unpack("!HHHH", reply[:8])
    if flags & 0x000F or ancount == 0:
        return None
    _name, end = _qname(reply, 12)
    rr = end + 4
    rdlength = struct.unpack("!H", reply[rr + 10 : rr + 12])[0]
    return socket.inet_ntoa(reply[rr + 12 : rr + 12 + rdlength])
