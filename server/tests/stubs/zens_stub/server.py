"""把桩挂到两个 HTTP 监听上:API(扩展调的《03》接口)与控制接口(`/_stub/*`)。

控制监听只绑 127.0.0.1(17 §5.1「只听本机回环」);传入别的地址直接报错,不给「顺手绑 0.0.0.0」的机会。
API 监听缺省也绑回环;联调覆盖文件里桩作为容器运行时才绑容器网卡(16:SEP-3.8)。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from tests.stubs.zens_stub.app import StubConfig, ZensStub
from tests.stubs.zens_stub.http import Request, Response
from tests.stubs.zens_stub.seeds import default_seed

LOOPBACK = "127.0.0.1"
MAX_REQUEST = 8 * 1024 * 1024


def _handler(stub: ZensStub, control: bool) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "zens-stub"

        def _serve(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_REQUEST:
                self.send_error(413)
                return
            body = self.rfile.read(length) if length else b""
            headers = {k: v for k, v in self.headers.items()}
            request = Request.build(self.command, self.path, headers, body, self.client_address[0])
            response = stub.control(request) if control else stub.handle(request)
            self._write(response)

        def _write(self, response: Response) -> None:
            if response.delay:
                time.sleep(response.delay)
            if response.hang:
                self.close_connection = True  # 超时类故障:睡完直接断开,不回应
                return
            raw = response.raw()
            self.send_response(response.status)
            if response.body is not None:
                self.send_header("Content-Type", "application/json; charset=utf-8")
            for name, value in response.headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _serve

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 覆盖基类签名
            return  # 请求记录在桩里(/_stub/requests),不打标准错误

    return Handler


def _url(srv: ThreadingHTTPServer) -> str:
    host, port = srv.server_address[:2]
    return f"http://{host!s}:{port}"


@dataclass
class StubServer:
    stub: ZensStub
    api: ThreadingHTTPServer
    control: ThreadingHTTPServer

    @property
    def api_url(self) -> str:
        return _url(self.api)

    @property
    def control_url(self) -> str:
        return _url(self.control)

    def close(self) -> None:
        for srv in (self.api, self.control):
            srv.shutdown()
            srv.server_close()


def serve(
    stub: ZensStub,
    api_host: str = LOOPBACK,
    api_port: int = 0,
    control_port: int = 0,
    control_host: str = LOOPBACK,
) -> StubServer:
    if control_host != LOOPBACK:
        raise ValueError("控制接口只听本机回环 127.0.0.1(17 §5.1)")
    stub.threaded = True
    api = ThreadingHTTPServer((api_host, api_port), _handler(stub, control=False))
    ctl = ThreadingHTTPServer((LOOPBACK, control_port), _handler(stub, control=True))
    for srv in (api, ctl):
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    return StubServer(stub, api, ctl)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tests.stubs.zens_stub", description="样例主程序桩"
    )
    parser.add_argument("--api-host", default=LOOPBACK)
    parser.add_argument("--api-port", type=int, default=8790)
    parser.add_argument("--control-port", type=int, default=8791)
    parser.add_argument("--seed", help="装载数据 JSON 文件;缺省用 seeds.default_seed()")
    parser.add_argument(
        "--extend", action="append", default=[], help="追加装载块(数据生成器 --load stub 的产出)"
    )
    parser.add_argument("--mode", choices=("single_tenant", "saas"), default="single_tenant")
    parser.add_argument("--timezone", default="Asia/Shanghai")
    args = parser.parse_args(argv)
    stub = ZensStub(config=StubConfig(mode=args.mode, timezone=args.timezone))
    if args.seed:
        with open(args.seed, encoding="utf-8") as fh:
            seed = json.load(fh)
    else:
        seed = default_seed()
    for path in args.extend:
        with open(path, encoding="utf-8") as fh:
            seed.setdefault("extend", []).extend(json.load(fh).get("extend", []))
    stub.load(seed)
    server = serve(stub, args.api_host, args.api_port, args.control_port)
    print(json.dumps({"api": server.api_url, "control": server.control_url}), flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        server.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
