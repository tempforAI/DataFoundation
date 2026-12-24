"""认证与分页夹具服务(17 §5.5;`06:C-20`–`C-24`)。

一个服务承载全部用例需要的端点;HTTP 接口连接器的用例把 `base_url` 指到它,按路径选行为:

| 路径 | 行为 | 用例 |
|---|---|---|
| `GET /auth/<种类>/items` | 五种认证各自校验(api_key 分头与查询串两种) | C-20 |
| `POST /oauth/token`、`GET /open/auth/token` | OAuth2 客户端凭据与「应用键换令牌」 | C-20 |
| `GET|POST /page/<种类>/items?total=` | 六种分页与三种坏分页 | C-21 |
| `GET /errors/business`、`/errors/business_ok` | HTTP 200 + `code = 1` / `code = 0` | C-22 |
| `GET /errors/retry_after?key=&times=` | 前 `times` 次 429 带 `Retry-After` | C-23 |
| `POST /errors/write_timeout?hang=` | 收下请求后不回应(计数) | C-23 |
| `GET /errors/huge?bytes=`、`/errors/gzip_bomb?bytes=` | 超大响应体、解压比远超 100 倍 | C-24 |
| `GET /errors/not_json`、`/errors/status/<码>`、`/errors/slow` | 非 JSON、指定状态码、慢 | C-25 |
| `* /echo` | 回显方法、路径、查询串、头(不含 Authorization 原文)、体 | C-26 |

请求序列在 `log`;`hits(key)` 给「重试了几次」「写端点只被调一次」这类断言。
"""

from __future__ import annotations

import gzip
import threading
from collections import Counter
from typing import Any

from tests.fixtures.httpkit import Request, RequestLog, Response, error, json_response, match
from tests.fixtures.mock_apis import auth, paging
from tests.support.clock import Clock, SystemClock

DEFAULT_TOTAL = 23


class AuthPagingFixture:
    def __init__(self, clock: Clock | None = None, token_ttl_seconds: int = 3600) -> None:
        self.creds = auth.Credentials()
        self.issuer = auth.TokenIssuer(self.creds, clock or SystemClock(), token_ttl_seconds)
        self.log = RequestLog()
        self._hits: Counter[str] = Counter()
        self._lock = threading.Lock()

    def hits(self, key: str) -> int:
        with self._lock:
            return self._hits[key]

    def _hit(self, key: str) -> int:
        with self._lock:
            self._hits[key] += 1
            return self._hits[key]

    def handle(self, request: Request) -> Response:
        response = self._route(request)
        self.log.add(request, response.status)
        return response

    def _route(self, request: Request) -> Response:
        path = request.path
        if path == "/oauth/token":
            return self.issuer.standard(request)
        if path == "/open/auth/token":
            return self.issuer.app_key(request)
        if path == "/echo":
            return self._echo(request)
        if (m := match("/auth/{kind}/items", path)) is not None:
            if m["kind"] not in auth.AUTH_KINDS:
                return error(404, "not_found", f"没有认证方式 {m['kind']}")
            denied = auth.check(m["kind"], request, self.creds, self.issuer)
            return denied or json_response({"items": paging.records(3), "auth": m["kind"]})
        if (m := match("/page/{kind}/items", path)) is not None:
            total = int(request.query.get("total", DEFAULT_TOTAL))
            return paging.serve(m["kind"], request, path, total)
        if path.startswith("/errors/"):
            return self._errors(request, path.removeprefix("/errors/"))
        return error(404, "not_found", f"没有 {path}")

    def _errors(self, request: Request, name: str) -> Response:
        q = request.query
        if name == "business":
            return json_response({"code": 1, "msg": "库存服务维护中,请稍后再试", "data": None})
        if name == "business_ok":
            return json_response({"code": 0, "msg": "ok", "data": paging.records(2)})
        if name == "retry_after":
            n = self._hit("retry_after:" + q.get("key", ""))
            if n <= int(q.get("times", 1)):
                status = int(q.get("status", 429))
                headers = {"Retry-After": q.get("seconds", "1")}
                return error(status, "rate_limited", "请稍后再试", headers=headers)
            return json_response({"items": paging.records(1), "attempt": n})
        if name == "write_timeout":
            self._hit("write_timeout:" + q.get("key", ""))
            return Response(hang=float(q.get("hang", 30)))
        if name == "huge":
            return _padded(int(q.get("bytes", 11 * 1024 * 1024)))
        if name == "gzip_bomb":
            return _bomb(int(q.get("bytes", 2 * 1024 * 1024)))
        if name == "not_json":
            body = "<html><body>维护中</body></html>".encode()
            return Response(200, body, "text/html; charset=utf-8")
        if name == "slow":
            return json_response({"items": paging.records(1)}, delay=float(q.get("seconds", 1)))
        if (m := match("status/{code}", name)) is not None:
            return error(int(m["code"]), "upstream", f"夹具按要求返回 {m['code']}")
        return error(404, "not_found", f"没有错误夹具 {name}")

    def _echo(self, request: Request) -> Response:
        headers = {k: v for k, v in request.headers.items() if k != "authorization"}
        doc: dict[str, Any] = {
            "method": request.method,
            "path": request.path,
            "query": request.query,
            "headers": headers,
            "has_authorization": "authorization" in request.headers,
            "body": request.json() if request.body else None,
        }
        return json_response(doc)


def _padded(size: int) -> Response:
    """解压前后都是 `size` 字节左右的合法 JSON:`{"pad": "xxxx…"}`。"""
    pad = max(size - len('{"pad": ""}'), 0)
    return Response(200, ('{"pad": "' + "x" * pad + '"}').encode())


def _bomb(size: int) -> Response:
    """gzip 压缩的大块重复内容:解压后 `size` 字节,压缩后约千分之一(比 100 倍上限高一个量级)。"""
    raw = _padded(size).body
    return Response(
        200, gzip.compress(raw, compresslevel=9, mtime=0), headers={"Content-Encoding": "gzip"}
    )
