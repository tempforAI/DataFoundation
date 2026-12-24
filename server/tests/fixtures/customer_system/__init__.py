"""客户系统写回桩(17 §5.5;`11:11-21`、`11-22`):动作的目标系统。

一组订单(`SO-1001`…`SO-1010`,初始状态「待审核」),读端点给预演的存在性检查用,写端点是动作真正调用的地方:

| 端点 | 说明 |
|---|---|
| `GET /api/orders/{id}` | 订单当前状态(预演的 `existence_check` 与前置条件读它) |
| `POST /api/orders/{id}/approve`、`/close` | 写入;状态不对 409 `state_conflict`;幂等键重放 |

可调的行为(Python 接口,用例在进程内调用):

- `behave("slow_success", order)`:写请求 15 秒后才成功(11-22 第一段);
- `behave("no_response", order)`:写请求收下后 40 秒不回应、也不生效(11-22 第二段,「结果未知」);
- `change_status(order, status)`:模拟「预览后被他人改了状态」(11-21);
  `mutate_after_read(order, status)` 让下一次 `GET` 之后自动改掉,纯 HTTP 流程也能复现;
- 秒数可改小给自测用(`seconds=`),缺省就是 11-22 写的 15 秒与 40 秒。

`write_calls(order)` 数写端点实际被调了几次(11-22「期间客户系统只被调用一次」);
`log` 是完整请求序列。
"""

from __future__ import annotations

import dataclasses
import threading
from dataclasses import dataclass, field
from typing import Any

from tests.fixtures.httpkit import Request, RequestLog, Response, error, json_response, match

PENDING, APPROVED, CLOSED = "待审核", "已审核", "已关闭"
SLOW_SUCCESS_SECONDS = 15.0
NO_RESPONSE_SECONDS = 40.0
TRANSITIONS = {"approve": (PENDING, APPROVED), "close": (APPROVED, CLOSED)}


@dataclass
class Order:
    id: str
    status: str = PENDING
    amount: float = 0.0
    version: int = 1
    history: list[dict[str, Any]] = field(default_factory=list)

    def view(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status,
            "amount": self.amount,
            "version": self.version,
        }


@dataclass
class Behavior:
    kind: str  # normal | slow_success | no_response
    seconds: float


class CustomerSystem:
    def __init__(self, orders: int = 10) -> None:
        self.orders = {
            f"SO-{1000 + n}": Order(f"SO-{1000 + n}", amount=round(1000 + n * 137.5, 2))
            for n in range(1, orders + 1)
        }
        self.log = RequestLog()
        self._behaviors: dict[str, Behavior] = {}
        self._after_read: dict[str, str] = {}
        self._idempotent: dict[str, Response] = {}
        self._writes: dict[str, int] = {}
        self._lock = threading.Lock()

    # ---- 控制
    def behave(self, kind: str, order: str = "*", seconds: float | None = None) -> None:
        if kind not in ("normal", "slow_success", "no_response"):
            raise ValueError(f"未知行为 {kind}")
        default = {"slow_success": SLOW_SUCCESS_SECONDS, "no_response": NO_RESPONSE_SECONDS}
        self._behaviors[order] = Behavior(
            kind, default.get(kind, 0.0) if seconds is None else seconds
        )

    def change_status(self, order: str, status: str, by: str = "他人") -> None:
        with self._lock:
            o = self.orders[order]
            o.status, o.version = status, o.version + 1
            o.history.append({"by": by, "status": status})

    def mutate_after_read(self, order: str, status: str) -> None:
        self._after_read[order] = status

    def write_calls(self, order: str) -> int:
        with self._lock:
            return self._writes.get(order, 0)

    # ---- HTTP
    def handle(self, request: Request) -> Response:
        response = self._route(request)
        self.log.add(request, response.status)
        return response

    def _route(self, request: Request) -> Response:
        if (m := match("/api/orders/{id}", request.path)) is not None and request.method == "GET":
            order = self.orders.get(m["id"])
            if order is None:
                return error(404, "not_found", "订单不存在")
            body = order.view()
            if m["id"] in self._after_read:  # 「预览之后被他人改了」:本次读到的还是旧值
                self.change_status(m["id"], self._after_read.pop(m["id"]))
            return json_response(body)
        m = match("/api/orders/{id}/{action}", request.path)
        if m is not None and request.method == "POST" and m["action"] in TRANSITIONS:
            return self._write(request, m["id"], m["action"])
        return error(404, "not_found", f"没有 {request.method} {request.path}")

    def _write(self, request: Request, order_id: str, action: str) -> Response:
        key = request.headers.get("idempotency-key")
        with self._lock:
            self._writes[order_id] = self._writes.get(order_id, 0) + 1
            if key and key in self._idempotent:
                return self._idempotent[key]
        behavior = (
            self._behaviors.get(order_id) or self._behaviors.get("*") or Behavior("normal", 0)
        )
        if behavior.kind == "no_response":
            return Response(hang=behavior.seconds)  # 不生效:对方系统「卡住」,结果未知
        response = self._apply(order_id, action)
        if key and response.status < 500:
            with self._lock:
                self._idempotent[key] = response
        if behavior.kind == "slow_success":
            return dataclasses.replace(response, delay=behavior.seconds)  # 重放时不再慢
        return response

    def _apply(self, order_id: str, action: str) -> Response:
        before, after = TRANSITIONS[action]
        with self._lock:
            order = self.orders.get(order_id)
            if order is None:
                return error(404, "not_found", "订单不存在")
            if order.status != before:
                return error(
                    409, "state_conflict", f"订单当前状态为「{order.status}」,不能{action}"
                )
            order.status, order.version = after, order.version + 1
            order.history.append({"by": "动作", "status": after})
            return json_response({"ok": True, "order": order.view()})
