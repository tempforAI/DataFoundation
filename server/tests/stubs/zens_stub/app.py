"""样例主程序桩的核心:状态、路由、故障注入与请求记录(17 §5.1)。

桩是一个纯处理器:`ZensStub.handle(Request) -> Response` 处理《03》里扩展会调用的接口,
`ZensStub.control(Request) -> Response` 处理测试控制接口 `/_stub/*`。两者都不碰套接字,所以单元测试
(网络被封)与契约适配器可以进程内直接调;`server.py` 只是把它们挂到两个 HTTP 监听上,
其中控制接口只听本机回环(17 §5.1「只听本机回环,桩之外不存在」)。

锁:状态读写在 `self.lock` 里;凡是要外呼扩展的处理(配对探活、拉目录、调工具、执行与取消回调)
都在锁外做外呼——扩展在处理这些调用时会反过来调桩(例如用代表令牌查可见集合),持锁外呼会死锁。
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from tests.stubs.zens_stub import tokens
from tests.stubs.zens_stub.auth import RateLimiter
from tests.stubs.zens_stub.http import Request, Response, StubError
from tests.stubs.zens_stub.state import (
    AuthCode,
    Client,
    Installation,
    Proposal,
    Tenant,
    extend_tenant,
    iso,
    load_tenant,
)
from tests.support.clock import Clock, SystemClock

Handler = Callable[["ZensStub", Request, dict[str, str]], Response]


@dataclass
class StubConfig:
    """部署级配置的桩内对应物(03 §1.2、§4.3:时区、部署形态、支持的协议版本、密钥是否配置)。"""

    mode: str = "single_tenant"  # single_tenant | saas
    timezone: str = "Asia/Shanghai"
    supported: list[str] = field(default_factory=lambda: ["1.0"])
    secret_key_configured: bool = True
    secret_grace_seconds: int = 3600  # 03 §4.3 旧密钥 1 小时宽限;控制接口可缩短(17 §5.1)
    zens_version: str = "0.0.0-stub"
    tool_call_timeout: float = 12.0  # 03 §13.1 各类外呼超时
    catalog_timeout: float = 5.0
    execute_timeout: float = 12.0
    cancel_timeout: float = 5.0
    health_timeout: float = 3.0


@dataclass
class Fault:
    """一条故障注入规则(17 §5.1「故障注入」)。

    kind:`timeout`(挂起不回应)、`status`(回 5xx 错误体)、`rate_limit`(429 + Retry-After)、
    `slow`(先睡 `seconds` 再正常处理)。`route` 是路由名(见 `ROUTES`)或 `*`;
    `remaining` 为 None 表示一直生效。
    """

    route: str
    kind: str
    status: int = 503
    seconds: float = 0.0
    retry_after: int = 30
    remaining: int | None = None

    def view(self) -> dict[str, Any]:
        return {
            "route": self.route,
            "kind": self.kind,
            "status": self.status,
            "seconds": self.seconds,
            "retry_after": self.retry_after,
            "remaining": self.remaining,
        }


@dataclass
class Route:
    name: str
    method: str
    pattern: re.Pattern[str]
    handler: Handler
    locked: bool = True


class ZensStub:
    def __init__(
        self,
        clock: Clock | None = None,
        config: StubConfig | None = None,
        transport: Any = None,
        threaded: bool = False,
    ) -> None:
        from tests.stubs.zens_stub.caller import UrllibTransport

        self.clock: Clock = clock or SystemClock()
        self.config = config or StubConfig()
        self.transport = transport or UrllibTransport()
        self.threaded = threaded
        self.lock = threading.RLock()
        self.token_offset = 0  # 秒;签发令牌时刻的偏移(17 §5.1「时钟偏移」)
        self.keyring = tokens.KeyRing()
        self.tenants: dict[str, Tenant] = {}
        self.clients: dict[str, Client] = {}
        self.installations: dict[str, Installation] = {}
        self.auth_codes: dict[str, AuthCode] = {}
        self.proposals: dict[str, Proposal] = {}
        self.limiter = RateLimiter()
        self.faults: list[Fault] = []
        self.log: list[dict[str, Any]] = []
        self.notifications: list[dict[str, Any]] = []  # 收到的 tools/changed
        self.inbox: list[dict[str, Any]] = []  # 扩展投递的站内通知(03 §11,notify.py)
        self.current_user: tuple[str, str] | None = None  # (租户, 成员):授权页的「当前登录用户」
        self.blocked: dict[tuple[str, str], datetime] = {}  # (IP, 路由) → Retry-After 截止
        self.breakers: dict[str, Any] = {}
        self.calls: list[dict[str, Any]] = []  # 桩主动外呼的记录(方向相反的请求日志)
        self._deferred: list[Callable[[], None]] = []

    # ------------------------------------------------------------ 时间

    def now(self) -> datetime:
        return self.clock.now()

    def token_now(self) -> datetime:
        return self.now() + timedelta(seconds=self.token_offset)

    # ------------------------------------------------------------ 装载

    def load(self, seed: dict[str, Any], replace: bool = True) -> None:
        """装载组织、本体、记录、可见集合,以及可选的现成登记与安装(格式见 README「装载格式」)。"""
        from tests.stubs.zens_stub import registry

        with self.lock:
            if replace:
                self.tenants.clear()
                self.clients.clear()
                self.installations.clear()
                self.auth_codes.clear()
                self.proposals.clear()
                self.inbox.clear()
            now = self.now()
            for raw in seed.get("tenants", []):
                self.tenants[raw["id"]] = load_tenant(raw, now)
            for raw in seed.get("extend", []):
                extend_tenant(self.tenants[raw["tenant_id"]], raw, now)
            for raw in seed.get("clients", []):
                registry.seed_client(self, raw)
            if seed.get("current_user"):
                cu = seed["current_user"]
                self.current_user = (cu["tenant_id"], cu["user_id"])
            self.keyring.active(now)

    def defer(self, task: Callable[[], None]) -> None:
        """处理完请求、放开锁之后再做的事(如 tools/changed 触发的目录重拉,03 §9.7)。"""
        self._deferred.append(task)

    # ------------------------------------------------------------ 入口

    def handle(self, request: Request) -> Response:
        if request.path.startswith("/_stub/"):
            # API 监听上不存在控制接口:与真主程序一样 404(16:SEP-1.8 / 17 §5.1)
            return StubError("not_found", "接口不存在").response()
        route, params = _match(API_ROUTES, request)
        response = self._run(route, params, request)
        self._flush()
        return response

    def control(self, request: Request) -> Response:
        from tests.stubs.zens_stub.control import CONTROL_ROUTES

        route, params = _match(CONTROL_ROUTES, request)
        if route is None:
            return StubError("not_found", "控制接口不存在").response()
        try:
            if route.locked:
                with self.lock:
                    response = route.handler(self, request, params)
            else:
                response = route.handler(self, request, params)
        except StubError as err:
            response = err.response()
        self._flush()
        return response

    def _run(self, route: Route | None, params: dict[str, str], request: Request) -> Response:
        now = self.now()
        name = route.name if route else "unknown"
        entry = self._log(request, name, now)
        fault = self._fault(name) if route else None
        response: Response
        if route is None:
            response = self._unknown(request)
        elif fault is not None and fault.kind != "slow":
            response = _fault_response(fault)
        else:
            try:
                if route.locked:
                    with self.lock:
                        response = route.handler(self, request, params)
                else:
                    response = route.handler(self, request, params)
            except StubError as err:
                response = err.response()
            if fault is not None:
                response.delay = fault.seconds
        entry["status"] = response.status
        if response.status == 429:
            wait = int(response.headers.get("Retry-After", "1"))
            self.blocked[(request.client_ip, name)] = now + timedelta(seconds=wait)
        return response

    def _unknown(self, request: Request) -> Response:
        """不在本桩路由里的 `/api/` 路径:带合格扩展令牌 → 403 extension_forbidden(03 §2.4 第 6 步),
        否则 404(桩只实现扩展会调的接口,主程序其它接口一律视为不存在)。"""
        from tests.stubs.zens_stub import auth

        if request.path.startswith("/api/") and auth.bearer_alg(request) == "EdDSA":
            try:
                with self.lock:
                    auth.identify(self, request)
            except StubError as err:
                return err.response()
            return StubError("extension_forbidden", "扩展令牌不能调用这个接口").response()
        return StubError("not_found", "接口不存在").response()

    def _flush(self) -> None:
        tasks, self._deferred = self._deferred, []
        for task in tasks:
            if self.threaded:
                threading.Thread(target=task, daemon=True).start()
            else:
                task()

    # ------------------------------------------------------------ 故障与记录

    def _fault(self, name: str) -> Fault | None:
        with self.lock:
            for fault in self.faults:
                if fault.route in (name, "*") and fault.remaining != 0:
                    if fault.remaining is not None:
                        fault.remaining -= 1
                    return fault
        return None

    def _log(self, request: Request, name: str, now: datetime) -> dict[str, Any]:
        """17 §5.1「查询记录」:方法、路径、时刻、批大小、是否遵守 Retry-After。"""
        key = (request.client_ip, name)
        respected: bool | None = None
        with self.lock:
            until = self.blocked.pop(key, None)
            if until is not None:
                respected = now >= until
            entry: dict[str, Any] = {
                "seq": len(self.log) + 1,
                "at": iso(now),
                "method": request.method,
                "path": request.path,
                "route": name,
                "client_ip": request.client_ip,
                "batch_size": _batch_size(request),
                "retry_after_respected": respected,
                "status": None,
            }
            self.log.append(entry)
        return entry


def _batch_size(request: Request) -> int | None:
    """upsert 的条数、判定模式的 id 数;其它请求为 None(「分批 ≤ 500」断言用)。"""
    if request.method != "POST" or not request.body:
        return None
    import json

    try:
        body = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if isinstance(body, dict):
        for key in ("items", "ids"):
            if isinstance(body.get(key), list):
                return len(body[key])
    return None


def _fault_response(fault: Fault) -> Response:
    if fault.kind == "timeout":
        return Response(504, None, hang=True, delay=fault.seconds or 30.0)
    if fault.kind == "rate_limit":
        err = StubError(
            "too_many_requests",
            "请求太频繁,请稍后再试",
            headers={"Retry-After": str(fault.retry_after)},
        )
        return err.response()
    code = "service_unavailable" if fault.status == 503 else "internal_error"
    resp = StubError(code, "注入的故障").response()
    resp.status = fault.status
    return resp


def _match(routes: list[Route], request: Request) -> tuple[Route | None, dict[str, str]]:
    allowed = False
    for route in routes:
        m = route.pattern.fullmatch(request.path)
        if m is None:
            continue
        allowed = True
        if route.method == request.method:
            return route, m.groupdict()
    if allowed:
        return None, {"__method__": "1"}
    return None, {}


def route(name: str, method: str, path: str, handler: Handler, locked: bool = True) -> Route:
    """`{name}` 占位换成命名组;一段只匹配一层路径。"""
    regex = re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", path)
    return Route(name, method, re.compile(regex), handler, locked)


def _api_routes() -> list[Route]:
    from tests.stubs.zens_stub import notify, openread, registry, upsert

    return [*registry.ROUTES, *openread.ROUTES, *upsert.ROUTES, *notify.ROUTES]


class _Lazy(list[Route]):
    """路由表在首次使用时装配,避免模块循环引用。"""

    def __iter__(self) -> Any:
        if not len(self):
            self.extend(_api_routes())
        return super().__iter__()


API_ROUTES: list[Route] = _Lazy()
