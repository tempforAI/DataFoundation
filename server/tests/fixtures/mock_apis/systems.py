"""三个接口模拟系统(《10》§5.1「接口模拟服务」;17 §5.5)。

| 系统 | 认证 | 分页 | 文档 |
|---|---|---|---|
| `eam` 设备管理 | API Key(请求头 `X-EAM-Key`) | 页码(`pageNo`/`pageSize`,从 1 起) | `docs/eam/` |
| `erp` 进销存 | 应用键换令牌,令牌放头 `X-Access-Token`(无前缀) | 偏移、游标 | `docs/erp/` |
| `mes` 生产执行 | v2 用 Bearer;老接口用 Basic | 链接(体里 `links.next`)、`Link` 头 | `docs/mes/` |

合起来覆盖页码、偏移、游标、链接四种分页与 API Key、OAuth2(应用键变体)、Bearer、Basic 四种认证。
每个系统不带认证地提供 `/openapi.json` 与 `/docs/guide.md`(自由文本说明,给「智能接入」读)。
数据按固定种子确定生成;设备编码 `EQ-0001`…`EQ-0120`、备件号与维保数据生成器(`maintenance/`)一致。
"""

from __future__ import annotations

import base64
import hashlib
import os
from collections.abc import Callable
from typing import Any

from tests.fixtures.httpkit import Request, RequestLog, Response, error, json_response, match
from tests.fixtures.maintenance.core import load_dict
from tests.fixtures.mock_apis.auth import Credentials, TokenIssuer
from tests.support.clock import Clock, SystemClock

DOCS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs")
SYSTEMS = ("eam", "erp", "mes")


def _h(*parts: object) -> int:
    return int.from_bytes(hashlib.sha256("/".join(map(str, parts)).encode()).digest()[:8], "big")


def _pick(values: list[Any], *parts: object) -> Any:
    return values[_h(*parts) % len(values)]


Handler = Callable[[Request, dict[str, str]], Response]


class MockSystem:
    """一个模拟系统:路由表 + 认证 + 文档。子类填 `routes` 与 `authorized`。"""

    key = ""

    def __init__(self, clock: Clock | None = None) -> None:
        self.creds = Credentials()
        self.issuer = TokenIssuer(self.creds, clock or SystemClock(), ttl_seconds=7200)
        self.log = RequestLog()
        self.routes: list[tuple[str, str, str, Handler]] = []  # (方法, 路径模式, 认证名, 处理)

    def doc(self, name: str) -> bytes:
        with open(os.path.join(DOCS_DIR, self.key, name), "rb") as fh:
            return fh.read()

    def handle(self, request: Request) -> Response:
        response = self._route(request)
        self.log.add(request, response.status)
        return response

    def _route(self, request: Request) -> Response:
        if request.path == "/openapi.json":
            return Response(200, self.doc("openapi.json"))
        if request.path == "/docs/guide.md":
            return Response(200, self.doc("guide.md"), "text/markdown; charset=utf-8")
        for method, pattern, scheme, fn in self.routes:
            params = match(pattern, request.path)
            if params is None or method != request.method:
                continue
            denied = self.authorized(scheme, request)
            return denied or fn(request, params)
        return error(404, "not_found", f"没有 {request.method} {request.path}")

    def authorized(self, scheme: str, request: Request) -> Response | None:
        raise NotImplementedError


def _page_args(request: Request, page: str, size: str, default: int) -> tuple[int, int]:
    return int(request.query.get(page, 1)), min(int(request.query.get(size, default)), 100)


# ---------------------------------------------------------------- 设备管理


class EamSystem(MockSystem):
    key = "eam"

    def __init__(self, clock: Clock | None = None) -> None:
        super().__init__(clock)
        plant = load_dict("plant")
        lines, shops = plant["lines"], plant["workshops"]
        cats = plant["equipment_categories"]
        self.devices = [
            {
                "deviceCode": f"EQ-{i:04d}",
                "deviceName": f"{_pick(cats, 'eam', i)['name']}{i:03d}",
                "lineName": lines[(i - 1) % len(lines)]["name"],
                "workshop": shops[(i - 1) // len(lines) % len(shops)],
                "category": _pick(cats, "eam", i)["name"],
                "status": _pick([1, 1, 1, 1, 2, 3], "eam-st", i),  # 1 在用 2 停用 3 报废
                "commissionDate": f"20{15 + _h('eam-y', i) % 10}-{1 + _h('eam-m', i) % 12:02d}-01",
            }
            for i in range(1, 121)
        ]
        self.fault_codes = [
            {"code": f"F{n:02d}", "name": name} for n, name in enumerate(plant["fault_types"], 1)
        ]
        self.routes = [
            ("GET", "/api/v1/devices", "key", self.list_devices),
            ("GET", "/api/v1/devices/{code}", "key", self.get_device),
            (
                "GET",
                "/api/v1/fault-codes",
                "key",
                lambda r, p: json_response({"code": 0, "msg": "success", "data": self.fault_codes}),
            ),
        ]

    def authorized(self, scheme: str, request: Request) -> Response | None:
        if request.headers.get("x-eam-key") == self.creds.api_key:
            return None
        return json_response({"code": 401001, "msg": "无效的 X-EAM-Key", "data": None}, 401)

    def list_devices(self, request: Request, params: dict[str, str]) -> Response:
        page, size = _page_args(request, "pageNo", "pageSize", 20)
        rows = self.devices
        if request.query.get("status"):
            rows = [d for d in rows if str(d["status"]) == request.query["status"]]
        chunk = rows[(page - 1) * size : page * size]
        pages = (len(rows) + size - 1) // size
        data = {"records": chunk, "total": len(rows), "pages": pages, "pageNo": page}
        return json_response({"code": 0, "msg": "success", "data": data})

    def get_device(self, request: Request, params: dict[str, str]) -> Response:
        for d in self.devices:
            if d["deviceCode"] == params["code"]:
                return json_response({"code": 0, "msg": "success", "data": d})
        return json_response({"code": 404001, "msg": "设备不存在", "data": None})


# ---------------------------------------------------------------- 进销存


class ErpSystem(MockSystem):
    key = "erp"

    def __init__(self, clock: Clock | None = None) -> None:
        super().__init__(clock)
        parts = load_dict("parts")
        self.parts = [
            {
                "part_no": f"{cat['code']}-{n:03d}",
                "part_name": f"{cat['name']}{n:03d}",
                "category": cat["name"],
                "unit_price": round(
                    float(cat["base_price"]) * (0.8 + (_h("erp-p", cat["code"], n) % 40) / 100), 2
                ),
                "supplier_code": _pick(parts["suppliers"], "erp-s", cat["code"], n)["code"],
            }
            for cat in parts["part_categories"]
            for n in range(1, int(parts["parts_per_category"]) + 1)
        ]
        self.suppliers = [
            {"supplier_code": s["code"], "supplier_name": s["name"], "city": s["city"]}
            for s in parts["suppliers"]
        ]
        self.moves = [
            {
                "move_id": f"MV{i:06d}",
                "part_no": _pick(self.parts, "erp-mv", i)["part_no"],
                "qty": 1 + _h("erp-q", i) % 20,
                "direction": _pick(["IN", "OUT", "OUT"], "erp-d", i),
                "moved_at": f"2026-{1 + i * 11 // 400:02d}-{1 + _h('erp-day', i) % 28:02d}"
                f"T{_h('erp-h', i) % 24:02d}:00:00+08:00",
            }
            for i in range(1, 401)
        ]
        self.routes = [
            ("GET", "/open/auth/token", "", lambda r, p: self.issuer.app_key(r)),
            ("GET", "/open/v2/parts", "token", self.list_parts),
            ("GET", "/open/v2/stock-moves", "token", self.list_moves),
            ("GET", "/open/v2/suppliers", "token", lambda r, p: json_response(self.suppliers)),
        ]

    def authorized(self, scheme: str, request: Request) -> Response | None:
        if not scheme or self.issuer.valid(request.headers.get("x-access-token", "")):
            return None
        return json_response({"code": 40100, "msg": "access-token 无效或已过期", "data": None}, 401)

    def list_parts(self, request: Request, params: dict[str, str]) -> Response:
        offset, limit = (
            int(request.query.get("offset", 0)),
            min(int(request.query.get("limit", 50)), 200),
        )
        return json_response(
            {"rows": self.parts[offset : offset + limit], "totalCount": len(self.parts)}
        )

    def list_moves(self, request: Request, params: dict[str, str]) -> Response:
        since = request.query.get("since", "")
        rows = [m for m in self.moves if m["moved_at"] >= since] if since else self.moves
        cursor = request.query.get("cursor")
        start = int(base64.urlsafe_b64decode(cursor + "==").decode()) if cursor else 0
        size = min(int(request.query.get("size", 100)), 200)
        nxt = start + size
        token = (
            base64.urlsafe_b64encode(str(nxt).encode()).decode().rstrip("=")
            if nxt < len(rows)
            else ""
        )
        return json_response({"items": rows[start:nxt], "nextCursor": token})


# ---------------------------------------------------------------- 生产执行


class MesSystem(MockSystem):
    key = "mes"
    BASIC_USER = "mes_reader"

    def __init__(self, clock: Clock | None = None) -> None:
        super().__init__(clock)
        plant = load_dict("plant")
        self.orders = [
            {
                "id": f"MES-2026-{i:05d}",
                "device": f"EQ-{1 + _h('mes-eq', i) % 120:04d}",
                "product": _pick(["齿轮箱壳体", "传动轴", "法兰盘", "端盖"], "mes-p", i),
                "planned_qty": 100 + _h("mes-q", i) % 900,
                "state": _pick(["RELEASED", "RUNNING", "DONE", "DONE", "DONE"], "mes-s", i),
                "start": f"2026-{1 + i * 11 // 300:02d}-{1 + _h('mes-d', i) % 28:02d}T06:00:00Z",
            }
            for i in range(1, 301)
        ]
        self.reports = [
            {
                "date": f"2026-11-{1 + d:02d}",
                "line": line["name"],
                "output": 500 + _h("mes-o", d, line["name"]) % 300,
            }
            for d in range(30)
            for line in plant["lines"]
        ]
        self.routes = [
            ("GET", "/mes/api/v2/work-orders", "bearer", self.list_orders),
            ("GET", "/mes/legacy/output-reports", "basic", self.list_reports),
        ]

    def authorized(self, scheme: str, request: Request) -> Response | None:
        header = request.headers.get("authorization", "")
        if scheme == "bearer" and header == f"Bearer {self.creds.bearer}":
            return None
        expected = base64.b64encode(
            f"{self.BASIC_USER}:{self.creds.basic_password}".encode()
        ).decode()
        if scheme == "basic" and header == f"Basic {expected}":
            return None
        challenge = 'Basic realm="mes-legacy"' if scheme == "basic" else 'Bearer realm="mes"'
        return error(401, "unauthorized", "认证失败", headers={"WWW-Authenticate": challenge})

    def list_orders(self, request: Request, params: dict[str, str]) -> Response:
        start, limit = (
            int(request.query.get("from", 0)),
            min(int(request.query.get("limit", 50)), 100),
        )
        nxt = start + limit
        url = (
            f"{request.base}/mes/api/v2/work-orders?from={nxt}&limit={limit}"
            if nxt < len(self.orders)
            else None
        )
        return json_response({"data": self.orders[start:nxt], "links": {"next": url}})

    def list_reports(self, request: Request, params: dict[str, str]) -> Response:
        page, per = _page_args(request, "page", "per_page", 30)
        rows = self.reports[(page - 1) * per : page * per]
        headers = {}
        if page * per < len(self.reports):
            url = f"{request.base}/mes/legacy/output-reports?page={page + 1}&per_page={per}"
            headers["Link"] = f'<{url}>; rel="next"'
        return json_response(rows, headers=headers)


def build(key: str, clock: Clock | None = None) -> MockSystem:
    return {"eam": EamSystem, "erp": ErpSystem, "mes": MesSystem}[key](clock)
