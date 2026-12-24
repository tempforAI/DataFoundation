#!/usr/bin/env python3
"""故障代理(《16》§6.5):夹在主程序与数据基座之间,按模式注入扩展侧故障。

用途:熔断演练 R5、在途上限 R6(16 §6.4)与网络演练。联调配对时清单的 `base_url` 指向本代理,
本代理转发到 df-server;浏览器访问的 `web_origin` 不经代理。只进联调覆盖文件(16:SEP-3.8),
不进正式编排——架构守卫 test-facility 与 check_deploy_separation 守着这一条。

模式(与《03》§17.1 样例扩展同名):
  normal          原样转发;目标连不上时直接断开客户端连接(与 down 等效,不编造错误页)
  down            拒绝连接(关闭监听,对方得到 connection refused)
  blackhole       接受连接,永不回应(直到对方放弃)
  slow:<秒>       睡够再原样转发
  huge            回 2 MB 的 200 响应
  garbage         四种坏回应轮换:非 JSON、错 id、HTML 错误页、缺 result
  err500          回 500
  redirect        回 302 到内网地址
  unauth          回 401
  flaky:<百分比>  按百分比确定性地失败(失败 = err500),成功失败尽量均匀交错,
                  50 时严格交替,不出现连续失败

控制端口只绑 127.0.0.1:
  GET  /_proxy/stats        {"mode", "counts": {模式: 收到的请求数}, "inflight",
                             "inflight_peak", "total"}
  POST /_proxy/mode         {"mode": "slow:20"}
  POST /_proxy/stats/reset  清零计数与峰值

不碰内容:除注入模式本身外,请求与响应原样转发;不记录请求体、响应体与令牌(本代理不写任何请求日志)。
只用 Python 标准库。
"""

from __future__ import annotations

import argparse
import http.client
import json
import re
import socket
import struct
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

LOOPBACK = "127.0.0.1"
HUGE_BYTES = 2 * 1024 * 1024  # 03 §17.1 huge = 2 MB(主程序上限 1 MB,03 §13.1)
REDIRECT_TARGET = "http://10.0.0.1/internal"  # 03 §17.1 redirect = 302 到内网地址
UPSTREAM_TIMEOUT = 300.0  # 超时判定是主程序的事(03 §13.1),代理自己不先断
HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-length",
}
MODE_RE = re.compile(
    r"^(normal|down|blackhole|huge|garbage|err500|redirect|unauth|slow:\d+(\.\d+)?|flaky:\d{1,3})$"
)


def parse_mode(text: str) -> str:
    if not MODE_RE.match(text):
        raise ValueError(f"不认识的模式 {text!r}")
    if text.startswith("flaky:") and not 0 <= int(text[6:]) <= 100:
        raise ValueError("flaky 百分比须在 0–100")
    return text


def flaky_fails(index: int, percent: int) -> bool:
    """第 index 次(从 0 数)请求是否失败:失败数按比例均匀累积(floor((i+1)p/100) 跳变时失败)。"""
    return (index + 1) * percent // 100 > index * percent // 100


@dataclass
class State:
    mode: str = "normal"
    counts: dict[str, int] = field(default_factory=dict)
    inflight: int = 0
    inflight_peak: int = 0
    flaky_index: int = 0
    garbage_index: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)
    stopping: threading.Event = field(default_factory=threading.Event)

    def enter(self) -> tuple[str, int]:
        """记一次请求;返回此刻的模式与该模式下的序号(flaky、garbage 轮换用)。"""
        with self.lock:
            mode = self.mode
            self.counts[mode] = self.counts.get(mode, 0) + 1
            self.inflight += 1
            self.inflight_peak = max(self.inflight_peak, self.inflight)
            seq = 0
            if mode.startswith("flaky:"):
                seq, self.flaky_index = self.flaky_index, self.flaky_index + 1
            elif mode == "garbage":
                seq, self.garbage_index = self.garbage_index, self.garbage_index + 1
            return mode, seq

    def leave(self) -> None:
        with self.lock:
            self.inflight -= 1

    def stats(self) -> dict[str, Any]:
        with self.lock:
            return {
                "mode": self.mode,
                "counts": dict(self.counts),
                "inflight": self.inflight,
                "inflight_peak": self.inflight_peak,
                "total": sum(self.counts.values()),
            }

    def reset(self) -> None:
        with self.lock:
            self.counts.clear()
            self.inflight_peak = self.inflight
            self.flaky_index = self.garbage_index = 0


def _abort(sock: socket.socket) -> None:
    """以 RST 断开(SO_LINGER 0):对方立刻看到连接被重置,而不是一个空的 HTTP 回应。"""
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    except OSError:
        pass


def _garbage(kind: int, request_id: Any) -> tuple[str, bytes]:
    """03 §17.1 garbage 的四种轮换;都回 200。

    主程序按「回应不合格」处理(03 §13 表:502、计入熔断)。"""
    if kind == 0:
        return "text/plain; charset=utf-8", b"this is not json"
    if kind == 1:
        doc = {"jsonrpc": "2.0", "id": "faultproxy-wrong-id", "result": {}}
        return "application/json", json.dumps(doc).encode()
    if kind == 2:
        html = "<html><body><h1>502 Bad Gateway</h1></body></html>"
        return "text/html; charset=utf-8", html.encode()
    return "application/json", json.dumps({"jsonrpc": "2.0", "id": request_id}).encode()


def _request_id(body: bytes) -> Any:
    try:
        doc = json.loads(body)
    except ValueError:
        return None
    return doc.get("id") if isinstance(doc, dict) else None


def make_handler(state: State, target: str) -> type[BaseHTTPRequestHandler]:
    parts = urlsplit(target)
    conn_cls = (
        http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    )
    base_path = parts.path.rstrip("/")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "faultproxy"

        def _serve(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            mode, seq = state.enter()
            try:
                self._dispatch(mode, seq, body)
            finally:
                state.leave()

        def _dispatch(self, mode: str, seq: int, body: bytes) -> None:
            if mode == "blackhole" or mode == "down":  # down:切换前已接受的连接按黑洞处理
                self._hold()
            elif mode.startswith("slow:"):
                time.sleep(float(mode[5:]))
                self._forward(body)
            elif mode == "huge":
                self._reply(200, "application/json", b'{"pad":"' + b"x" * HUGE_BYTES + b'"}')
            elif mode == "garbage":
                self._reply(200, *_garbage(seq % 4, _request_id(body)))
            elif mode == "err500" or (
                mode.startswith("flaky:") and flaky_fails(seq, int(mode[6:]))
            ):
                err = {"error": {"code": "internal_error", "message": "faultproxy err500"}}
                self._reply(500, "application/json", json.dumps(err).encode())
            elif mode == "redirect":
                self._reply(302, "text/plain", b"", {"Location": REDIRECT_TARGET})
            elif mode == "unauth":
                err = {"error": {"code": "unauthorized", "message": "faultproxy unauth"}}
                self._reply(401, "application/json", json.dumps(err).encode())
            else:
                self._forward(body)

        def _hold(self) -> None:
            """不回应,直到对方断开或代理停止。"""
            self.close_connection = True
            self.connection.settimeout(0.5)
            while not state.stopping.is_set():
                try:
                    if self.connection.recv(1024) == b"":
                        return
                except TimeoutError:
                    continue
                except OSError:
                    return

        def _forward(self, body: bytes) -> None:
            headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP}
            if body:
                headers["Content-Length"] = str(len(body))
            conn = conn_cls(parts.hostname or LOOPBACK, parts.port, timeout=UPSTREAM_TIMEOUT)
            try:
                conn.request(self.command, base_path + self.path, body or None, headers)
                upstream = conn.getresponse()
                payload = upstream.read()
                status, reason = upstream.status, upstream.reason
                resp_headers = [
                    (k, v) for k, v in upstream.getheaders() if k.lower() not in HOP_BY_HOP
                ]
            except (OSError, http.client.HTTPException):
                # 目标不可达:断开客户端连接,不编造 HTTP 错误页(16 §6.5「目标不可达」)
                self.close_connection = True
                _abort(self.connection)
                return
            finally:
                conn.close()
            self.send_response(status, reason)
            for name, value in resp_headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _reply(
            self, status: int, ctype: str, payload: bytes, extra: dict[str, str] | None = None
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _serve

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 覆盖基类签名
            return  # 不记录请求(16 §6.5「不记录请求体与令牌」)

    return Handler


class FaultProxy:
    """代理监听(可因 down 关停并在同一端口重开)+ 只绑回环的控制监听。"""

    def __init__(self, target: str, listen: tuple[str, int], control_port: int = 0) -> None:
        self.state = State()
        self.target = target
        self.listen_host = listen[0]
        self._handler = make_handler(self.state, target)
        self._proxy: ThreadingHTTPServer | None = None
        self._lock = threading.Lock()
        self.port = int(self._start_proxy(listen[1]).server_address[1])
        self._control = ThreadingHTTPServer((LOOPBACK, control_port), self._control_handler())
        self._control.daemon_threads = True
        threading.Thread(target=self._control.serve_forever, args=(0.1,), daemon=True).start()

    @property
    def proxy_url(self) -> str:
        return f"http://{self.listen_host}:{self.port}"

    @property
    def control_url(self) -> str:
        return f"http://{LOOPBACK}:{self._control.server_address[1]}"

    def _start_proxy(self, port: int) -> ThreadingHTTPServer:
        srv = ThreadingHTTPServer((self.listen_host, port), self._handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, args=(0.1,), daemon=True).start()
        self._proxy = srv
        return srv

    def _stop_proxy(self) -> None:
        if self._proxy is not None:
            self._proxy.shutdown()
            self._proxy.server_close()
            self._proxy = None

    def set_mode(self, mode: str) -> None:
        mode = parse_mode(mode)
        with self._lock:
            with self.state.lock:
                self.state.mode = mode
                self.state.flaky_index = self.state.garbage_index = 0
            if mode == "down":
                self._stop_proxy()  # 真正的拒绝连接:端口上没有监听
            elif self._proxy is None:
                self._start_proxy(self.port)

    def close(self) -> None:
        self.state.stopping.set()
        with self._lock:
            self._stop_proxy()
        self._control.shutdown()
        self._control.server_close()

    def _control_handler(self) -> type[BaseHTTPRequestHandler]:
        proxy = self

        class Control(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _send(self, status: int, doc: Any) -> None:
                raw = json.dumps(doc, ensure_ascii=False).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.path == "/_proxy/stats":
                    self._send(200, proxy.state.stats())
                else:
                    self._send(404, {"error": "not_found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                if self.path == "/_proxy/stats/reset":
                    proxy.state.reset()
                    self._send(200, proxy.state.stats())
                    return
                if self.path != "/_proxy/mode":
                    self._send(404, {"error": "not_found"})
                    return
                try:
                    proxy.set_mode(str(json.loads(raw).get("mode", "")))
                except (ValueError, AttributeError) as exc:
                    self._send(400, {"error": str(exc)})
                    return
                self._send(200, proxy.state.stats())

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        return Control


def _hostport(text: str) -> tuple[str, int]:
    host, _, port = text.rpartition(":")
    return host or LOOPBACK, int(port)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="故障代理(《16》§6.5)")
    parser.add_argument("--target", required=True, help="转发目标,如 http://df-server:8000")
    parser.add_argument("--listen", default="127.0.0.1:9100", help="代理监听 host:port")
    parser.add_argument("--control-port", type=int, default=9101, help="控制端口(只绑 127.0.0.1)")
    parser.add_argument("--mode", default="normal")
    args = parser.parse_args(argv)
    proxy = FaultProxy(args.target, _hostport(args.listen), args.control_port)
    proxy.set_mode(args.mode)
    print(json.dumps({"proxy": proxy.proxy_url, "control": proxy.control_url}), flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        proxy.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
