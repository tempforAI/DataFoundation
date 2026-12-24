"""架构守卫:用语法树检查 `server/datafoundation/` 的模块边界(17 §2.1「架构守卫」、00 §5.1)。

每条守卫 = 规则 + 至少一个**必被抓到的反例** + 至少一个**必须放行的正例**(00 §5.1、17 §2.1)。
`test_guards.py` 对每条守卫做三件事:真实代码零违规、反例被抓到、正例不误报。反例与正例都是写在这里的
源码字符串,扫描时假装它们位于给定的包内路径,不落盘、不导入。

怎么加一条守卫:写一个 `Guard` 子类(`id`、`refs`、`check`、`counterexamples`、`allowed_examples`),
追加进文件末尾的 `GUARDS`;测试会自动覆盖它。不允许为了让真实代码通过而给守卫加例外路径——
确需例外时先改对应分册并在《19》登记(16 §1.4 F1/F4)。
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[2] / "datafoundation"


@dataclass(frozen=True)
class Violation:
    guard: str
    path: str
    line: int
    message: str

    def __str__(self) -> str:
        return f"[{self.guard}] {self.path}:{self.line} {self.message}"


@dataclass(frozen=True)
class Sample:
    """一段假装位于 `path`(相对 `server/`,如 `datafoundation/gateway/x.py`)的源码。"""

    path: str
    source: str


@dataclass
class Imports:
    """模块内的导入别名:`import duckdb as d` → modules["d"] = "duckdb";
    `from duckdb import connect as c` → names["c"] = "duckdb.connect"。"""

    modules: dict[str, str] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)

    @classmethod
    def of(cls, tree: ast.AST) -> Imports:
        result = cls()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        result.modules[alias.asname] = alias.name
                    else:
                        top = alias.name.split(".")[0]
                        result.modules[top] = top
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                for alias in node.names:
                    result.names[alias.asname or alias.name] = f"{node.module}.{alias.name}"
        return result

    def qualname(self, node: ast.AST) -> str | None:
        """把 `d.connect`、`c` 这样的表达式还原成 `duckdb.connect`;还原不了返回 None。"""
        if isinstance(node, ast.Name):
            if node.id in self.names:
                return self.names[node.id]
            if node.id in self.modules:
                return self.modules[node.id]
            return None
        if isinstance(node, ast.Attribute):
            base = self.qualname(node.value)
            return f"{base}.{node.attr}" if base else None
        return None


def imported_modules(tree: ast.AST) -> Iterator[tuple[int, str]]:
    """模块里导入的全部模块全名(相对导入不算:它们只能指向本包内部)。"""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            yield node.lineno, node.module
            for alias in node.names:
                yield node.lineno, f"{node.module}.{alias.name}"


def string_constants(tree: ast.AST) -> Iterator[tuple[int, str]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value


def in_package(path: str, *packages: str) -> bool:
    return any(path.startswith(f"datafoundation/{p}/") for p in packages)


class Guard:
    id: str = ""
    refs: tuple[str, ...] = ()
    description: str = ""

    def check(self, path: str, tree: ast.Module) -> list[Violation]:
        raise NotImplementedError

    def counterexamples(self) -> list[Sample]:
        raise NotImplementedError

    def allowed_examples(self) -> list[Sample]:
        raise NotImplementedError

    def violation(self, path: str, line: int, message: str) -> Violation:
        return Violation(self.id, path, line, message)


# -------------------------------------------- 1 引擎连接只在 engine.factory


class DuckdbConnectGuard(Guard):
    id = "duckdb-connect"
    refs = ("08:S-01", "16:SEP-2.2")
    description = "`duckdb.connect` 只允许出现在 engine/factory.py(建立顺序由一处实现,08 §2.2)"
    allowed_file = "datafoundation/engine/factory.py"

    def check(self, path: str, tree: ast.Module) -> list[Violation]:
        if path == self.allowed_file:
            return []
        imports = Imports.of(tree)
        found: list[Violation] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute | ast.Name) and not isinstance(
                getattr(node, "ctx", None), ast.Store
            ):
                if imports.qualname(node) == "duckdb.connect":
                    found.append(
                        self.violation(
                            path, node.lineno, "在 engine.factory 之外引用 duckdb.connect"
                        )
                    )
        for line, name in imported_modules(tree):
            if name == "duckdb.connect":
                found.append(
                    self.violation(path, line, "在 engine.factory 之外导入 duckdb.connect")
                )
        return found

    def counterexamples(self) -> list[Sample]:
        return [
            Sample(
                "datafoundation/gateway/run.py", "import duckdb\ncon = duckdb.connect(':memory:')\n"
            ),
            Sample("datafoundation/pipeline/x.py", "import duckdb as d\nopen_ = d.connect\n"),
            Sample("datafoundation/engine/session.py", "from duckdb import connect as c\nc()\n"),
        ]

    def allowed_examples(self) -> list[Sample]:
        return [
            Sample(self.allowed_file, "import duckdb\ncon = duckdb.connect(':memory:')\n"),
            Sample(
                "datafoundation/engine/types.py", "import duckdb\nT = duckdb.DuckDBPyConnection\n"
            ),
        ]


# -------------------------------------------- 2 Postgres 连接只在 store、connect

PG_DRIVERS = ("asyncpg", "psycopg", "psycopg2", "psycopg_pool", "pg8000", "sqlalchemy")


class PostgresConnectGuard(Guard):
    id = "pg-connect"
    refs = ("16:SEP-2.2",)
    description = (
        "Postgres 驱动只在 store(元数据库,只用 DF_DB_URL)与 connect"
        "(按数据源登记、经外呼检查)里导入;"
        "元数据库连接串变量只在 store 与 config 里读取"
    )

    def check(self, path: str, tree: ast.Module) -> list[Violation]:
        found: list[Violation] = []
        if not in_package(path, "store", "connect"):
            for line, name in imported_modules(tree):
                if name.split(".")[0] in PG_DRIVERS:
                    found.append(
                        self.violation(
                            path, line, f"在 store/connect 之外导入 Postgres 驱动 {name}"
                        )
                    )
        if not in_package(path, "store") and path != "datafoundation/config.py":
            for line, value in string_constants(tree):
                if value in ("DF_DB_URL", "DF_DB_ADMIN_URL"):
                    found.append(
                        self.violation(path, line, f"在 store 之外读取元数据库连接串 {value}")
                    )
        return found

    def counterexamples(self) -> list[Sample]:
        return [
            Sample("datafoundation/gateway/q.py", "import asyncpg\n"),
            Sample("datafoundation/policy/q.py", "from psycopg import connect\n"),
            Sample("datafoundation/connect/q.py", "import os\nurl = os.environ['DF_DB_URL']\n"),
            Sample("datafoundation/ai/q.py", "from sqlalchemy import create_engine\n"),
        ]

    def allowed_examples(self) -> list[Sample]:
        return [
            Sample(
                "datafoundation/store/pool.py",
                "import asyncpg\nimport os\nu = os.environ['DF_DB_URL']\n",
            ),
            Sample("datafoundation/connect/pg.py", "import asyncpg\n"),
        ]


# -------------------------------------------- 3 调主程序的客户端只在 bridge

ZENS_ENV = ("DF_ZENS_URL", "DF_ZENS_WEB_URL", "DF_ZENS_CA_FILE")
ZENS_ATTRS = ("zens_url", "zens_web_url", "zens_ca_file")
ZENS_PATH_PREFIXES = ("/api/v1/open/", "/api/v1/oauth/", "/oauth/authorize")


class ZensClientGuard(Guard):
    id = "zens-client"
    refs = ("16:SEP-1.7",)
    description = (
        "主程序地址、证书与扩展接口路径只在 bridge 里使用(调主程序的客户端只在 bridge 构造);"
        "任何地方都不出现 /internal/ 路径(03 §1.3)"
    )

    def check(self, path: str, tree: ast.Module) -> list[Violation]:
        found: list[Violation] = []
        outside = not in_package(path, "bridge") and path != "datafoundation/config.py"
        for line, value in string_constants(tree):
            if "/internal/" in value:
                found.append(self.violation(path, line, "出现主程序内部路径 /internal/"))
            if outside and (value in ZENS_ENV or value.startswith(ZENS_PATH_PREFIXES)):
                found.append(
                    self.violation(path, line, f"在 bridge 之外使用主程序地址或路径 {value!r}")
                )
        if outside:
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and node.attr in ZENS_ATTRS:
                    found.append(
                        self.violation(path, node.lineno, f"在 bridge 之外读取 {node.attr}")
                    )
        return found

    def counterexamples(self) -> list[Sample]:
        return [
            Sample(
                "datafoundation/actions/send.py",
                "import httpx\n"
                "def f(settings):\n    return httpx.Client(base_url=settings.zens_url)\n",
            ),
            Sample("datafoundation/connect/x.py", "PATH = '/api/v1/open/records/upsert'\n"),
            Sample("datafoundation/bridge/paths.py", "DEBUG = '/internal/agent/turns'\n"),
            Sample("datafoundation/ai/x.py", "import os\nu = os.environ.get('DF_ZENS_URL')\n"),
        ]

    def allowed_examples(self) -> list[Sample]:
        return [
            Sample("datafoundation/bridge/paths.py", "TOKEN = '/api/v1/oauth/token'\n"),
            Sample(
                "datafoundation/bridge/client.py",
                "import httpx\n"
                "def f(settings):\n    return httpx.Client(base_url=settings.zens_url)\n",
            ),
            Sample("datafoundation/connect/http.py", "import httpx\nc = httpx.Client()\n"),
        ]


# -------------------------------------------- 4 错误体只在一处构造

ERROR_BODY_FILE = "datafoundation/api/errors.py"


def _is_jsonrpc_error(value: ast.expr) -> bool:
    """JSON-RPC 2.0 的错误对象(MCP 工具服务,03 §13.2):码是整数、没有 details。

    它不是 02 §12 的错误体,不受「只在一处构造」约束。
    """
    if not isinstance(value, ast.Dict):
        return False
    keys = {
        k.value: v
        for k, v in zip(value.keys, value.values, strict=True)
        if isinstance(k, ast.Constant)
    }
    code = keys.get("code")
    if isinstance(code, ast.UnaryOp) and isinstance(code.op, ast.USub):
        code = code.operand
    return (
        "details" not in keys
        and isinstance(code, ast.Constant)
        and isinstance(code.value, int)
        and not isinstance(code.value, bool)
    )


class ErrorBodyGuard(Guard):
    id = "error-body"
    refs = ("02 §12", "12 §1")
    description = '对外错误体 {"error":{"code","message","details"}} 只在 api/errors.py 一处构造'

    def check(self, path: str, tree: ast.Module) -> list[Violation]:
        if path == ERROR_BODY_FILE:
            return []
        found: list[Violation] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values, strict=True):
                    if (
                        isinstance(key, ast.Constant)
                        and key.value == "error"
                        and not _is_jsonrpc_error(value)
                    ):
                        found.append(
                            self.violation(path, node.lineno, "在 api/errors.py 之外构造错误体")
                        )
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "dict"
            ):
                if any(kw.arg == "error" for kw in node.keywords):
                    found.append(
                        self.violation(
                            path, node.lineno, "在 api/errors.py 之外用 dict(error=…) 构造错误体"
                        )
                    )
        return found

    def counterexamples(self) -> list[Sample]:
        return [
            Sample(
                "datafoundation/gateway/api.py",
                "def f(c):\n    return {'error': {'code': c, 'message': '', 'details': {}}}\n",
            ),
            Sample("datafoundation/openapi/x.py", "body = dict(error={'code': 'rate_limited'})\n"),
            Sample(
                "datafoundation/bridge/mcp.py",
                "x = {'jsonrpc': '2.0', 'error': {'code': -32602, 'details': 1}}\n",
            ),
        ]

    def allowed_examples(self) -> list[Sample]:
        return [
            Sample(
                ERROR_BODY_FILE,
                "def body(c, m, d):\n"
                "    return {'error': {'code': c, 'message': m, 'details': d}}\n",
            ),
            Sample(
                "datafoundation/bridge/mcp.py",
                "x = {'jsonrpc': '2.0', 'id': 1,\n"
                "     'error': {'code': -32602, 'message': 'Invalid params'}}\n",
            ),
        ]


# -------------------------------------------- 5 生产装配路径上没有替换执行器的入口

SUBSTITUTION_FUNCS = {
    f"{verb}_{noun}"
    for verb in ("set", "override", "replace", "swap", "install")
    for noun in ("executor", "engine", "probe")
}
SUBSTITUTION_PARAMS = {"executor_override", "engine_override", "engine_probe", "probe"}


class EngineSubstitutionGuard(Guard):
    id = "engine-substitution"
    refs = ("17:17-09", "17 §5.3", "21:HC-15")
    description = (
        "生产代码不导入测试代码与桩、不读 DF_TEST_* 变量、不提供替换执行器的函数或参数"
        "(可替换的执行器在生产里就是绕过网关直连引擎的入口)"
    )

    def check(self, path: str, tree: ast.Module) -> list[Violation]:
        found: list[Violation] = []
        for line, name in imported_modules(tree):
            parts = name.split(".")
            if parts[0] == "tests" or any("stub" in p or "probe" in p for p in parts):
                found.append(self.violation(path, line, f"生产代码导入测试代码或桩 {name}"))
        for line, value in string_constants(tree):
            if value.startswith("DF_TEST_"):
                found.append(self.violation(path, line, f"生产代码读取测试变量 {value}"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                if node.name in SUBSTITUTION_FUNCS:
                    found.append(
                        self.violation(path, node.lineno, f"生产代码提供替换入口 {node.name}()")
                    )
                args = node.args.args + node.args.kwonlyargs + node.args.posonlyargs
                for arg in args:
                    if arg.arg in SUBSTITUTION_PARAMS:
                        found.append(
                            self.violation(path, arg.lineno, f"生产代码提供替换参数 {arg.arg}")
                        )
        return found

    def counterexamples(self) -> list[Sample]:
        return [
            Sample(
                "datafoundation/engine/factory.py",
                "def build(tenant, executor_override=None):\n    pass\n",
            ),
            Sample("datafoundation/engine/api.py", "def set_executor(e):\n    pass\n"),
            Sample(
                "datafoundation/gateway/run.py",
                "from tests.support.engine_probe import EngineProbe\n",
            ),
            Sample(
                "datafoundation/engine/x.py", "import os\nflag = os.environ.get('DF_TEST_ENGINE')\n"
            ),
        ]

    def allowed_examples(self) -> list[Sample]:
        return [Sample("datafoundation/engine/factory.py", "def build(tenant, role):\n    pass\n")]


# -------------------------------------------- 6 产品代码不导入实测代码、不改 sys.path


class ResearchImportGuard(Guard):
    id = "research-import"
    refs = ("00 §5.1 实测代码", "21 §5", "16:SEP-1.6")
    description = (
        "产品代码不得导入 research/poc 的实测代码,不得改 sys.path"
        "(移植要复制进 server/ 并按分册回改)"
    )

    def check(self, path: str, tree: ast.Module) -> list[Violation]:
        found: list[Violation] = []
        for line, name in imported_modules(tree):
            if name.split(".")[0] in ("research", "poc"):
                found.append(self.violation(path, line, f"产品代码导入实测代码 {name}"))
        imports = Imports.of(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                target = imports.qualname(node.func.value)
                if target == "sys.path":
                    found.append(self.violation(path, node.lineno, "产品代码修改 sys.path"))
        return found

    def counterexamples(self) -> list[Sample]:
        return [
            Sample("datafoundation/gateway/x.py", "from research.poc.v1_rewrite import gateway\n"),
            Sample(
                "datafoundation/gateway/y.py", "import sys\nsys.path.insert(0, '../research/poc')\n"
            ),
        ]

    def allowed_examples(self) -> list[Sample]:
        return [Sample("datafoundation/gateway/x.py", "import sys\nprint(sys.path[0])\n")]


# -------------------------------------------- 7 业务代码不直接读系统时钟

CLOCK_CALLS = {
    "datetime.datetime.now",
    "datetime.datetime.utcnow",
    "datetime.datetime.today",
    "datetime.date.today",
    "time.time",
    "time.time_ns",
    "time.localtime",
    "time.gmtime",
}


class SystemClockGuard(Guard):
    id = "system-clock"
    refs = ("17 §2.2", "00 §5.1 时间")
    description = (
        "业务代码不直接读系统时钟,经注入时钟;只有名为 clock.py 的模块可以读(单调时钟不受限)"
    )

    def check(self, path: str, tree: ast.Module) -> list[Violation]:
        if path.endswith("/clock.py"):
            return []
        imports = Imports.of(tree)
        found: list[Violation] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = imports.qualname(node.func)
                if name in CLOCK_CALLS:
                    found.append(self.violation(path, node.lineno, f"直接读系统时钟 {name}()"))
        return found

    def counterexamples(self) -> list[Sample]:
        return [
            Sample(
                "datafoundation/policy/x.py",
                "from datetime import datetime\nnow = datetime.now()\n",
            ),
            Sample("datafoundation/jobs/x.py", "import time\nt = time.time()\n"),
            Sample("datafoundation/audit/x.py", "import datetime as dt\nd = dt.date.today()\n"),
        ]

    def allowed_examples(self) -> list[Sample]:
        return [
            Sample(
                "datafoundation/jobs/clock.py",
                "from datetime import UTC, datetime\nn = datetime.now(UTC)\n",
            ),
            Sample("datafoundation/gateway/t.py", "import time\nt0 = time.monotonic()\n"),
        ]


# -------------------------------------------- 8 请求编号只由中间件生成

REQUEST_ID_FILE = "datafoundation/api/middleware.py"


def _is_request_id_header(value: object) -> bool:
    if isinstance(value, bytes):
        value = value.decode("latin-1")
    return isinstance(value, str) and value.strip().lower() == "x-request-id"


class RequestIdGuard(Guard):
    id = "request-id"
    refs = ("12:12-01", "02 §12", "03 §13.1")
    description = (
        "`X-Request-ID` 头名只出现在 api/middleware.py:请求编号由中间件生成写响应头,"
        "任何地方都不读请求头自带的值"
    )

    def check(self, path: str, tree: ast.Module) -> list[Violation]:
        if path == REQUEST_ID_FILE:
            return []
        found: list[Violation] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and _is_request_id_header(node.value):
                found.append(self.violation(path, node.lineno, "在中间件之外引用 X-Request-ID 头"))
        return found

    def counterexamples(self) -> list[Sample]:
        return [
            Sample(
                "datafoundation/api/sources.py",
                "def rid(request):\n    return request.headers.get('X-Request-ID')\n",
            ),
            Sample(
                "datafoundation/bridge/mcp.py",
                "def rid(scope):\n    return dict(scope['headers']).get(b'x-request-id')\n",
            ),
        ]

    def allowed_examples(self) -> list[Sample]:
        return [
            Sample(REQUEST_ID_FILE, "HEADER = b'x-request-id'\n"),
            Sample(
                "datafoundation/api/sources.py",
                "def rid(request):\n    return request.state.request_id\n",
            ),
            Sample(
                "datafoundation/api/errors.py",
                '"""错误体里没有请求编号(只在响应头 X-Request-ID)。"""\n',
            ),
        ]


# -------------------------------------------- 9 租户上下文只在 store/db.py 设置

TENANT_SETTING_FILE = "datafoundation/store/db.py"
_SETS_TENANT = re.compile(
    r"(?i)(set_config\s*\(\s*'app\.tenant_id'|\bset\s+(local\s+|session\s+)?app\.tenant_id\b)"
)


class TenantSettingGuard(Guard):
    id = "tenant-setting"
    refs = ("05 §1.4", "15:V-04")
    description = (
        "设置 `app.tenant_id` 只在 store/db.py(事务级 set_config);别处写会话级 SET 会把租户带给"
        "连接池里下一个请求"
    )

    def check(self, path: str, tree: ast.Module) -> list[Violation]:
        if path == TENANT_SETTING_FILE:
            return []
        return [
            self.violation(path, line, "在 store/db.py 之外设置租户上下文")
            for line, text in string_constants(tree)
            if _SETS_TENANT.search(text)
        ]

    def counterexamples(self) -> list[Sample]:
        return [
            Sample(
                "datafoundation/gateway/x.py",
                "async def f(tx, t):\n    await tx.execute(f\"SET app.tenant_id = '{t}'\")\n",
            ),
            Sample(
                "datafoundation/jobs/x.py",
                "SQL = \"SELECT set_config('app.tenant_id', $1, false)\"\n",
            ),
            Sample("datafoundation/api/x.py", "SQL = 'set local app.tenant_id = $1'\n"),
        ]

    def allowed_examples(self) -> list[Sample]:
        return [
            Sample(
                TENANT_SETTING_FILE, "_SET = \"SELECT set_config('app.tenant_id', $1, true)\"\n"
            ),
            Sample(
                "datafoundation/store/errors.py",
                "# unrecognized configuration parameter \"app.tenant_id\"\nX = 'app.tenant_id'\n",
            ),
        ]


# -------------------------------------------- 10 测试设施不进生产装配路径

# 测试设施(P1-04)的模块名片段与控制面路径;生产代码里出现任何一个都说明有人把桩接进了产品
TEST_FACILITY_MODULES = ("zens_stub", "faultproxy", "mock_apis", "customer_system", "httpkit")
TEST_FACILITY_STRINGS = (
    "/_stub/",
    "/_proxy/",
    "tests/stubs",
    "tests/fixtures",
    "tests.stubs",
    "tests.fixtures",
    "scripts/drill",
    "faultproxy",
    "zens_stub",
)


class TestFacilityGuard(Guard):
    __test__ = False  # 名字以 Test 开头,别让 pytest 当成用例类收集

    id = "test-facility"
    refs = ("17 §5.3", "17 §5.1")
    description = (
        "样例主程序桩、夹具服务、数据生成器与故障代理只在测试与联调里用:生产代码不导入它们,"
        "不引用桩与故障代理的控制路径(/_stub/、/_proxy/),也不按路径或模块名去拉起它们"
    )

    def check(self, path: str, tree: ast.Module) -> list[Violation]:
        found: list[Violation] = []
        for line, name in imported_modules(tree):
            parts = name.split(".")
            if (
                parts[0] == "tests"
                or name.startswith("scripts.drill")
                or any(p in TEST_FACILITY_MODULES for p in parts)
            ):
                found.append(self.violation(path, line, f"生产代码导入测试设施 {name}"))
        for line, value in string_constants(tree):
            hit = next((m for m in TEST_FACILITY_STRINGS if m in value), None)
            if hit is not None:
                found.append(self.violation(path, line, f"生产代码引用测试设施 {hit!r}"))
        return found

    def counterexamples(self) -> list[Sample]:
        return [
            Sample(
                "datafoundation/bridge/client.py", "from tests.stubs.zens_stub import ZensStub\n"
            ),
            Sample(
                "datafoundation/connect/http.py", "from tests.fixtures.mock_apis import build\n"
            ),
            Sample("datafoundation/jobs/drill.py", "import scripts.drill.faultproxy as fp\n"),
            Sample("datafoundation/bridge/admin.py", "RESET = '/_stub/reset'\n"),
            Sample("datafoundation/jobs/x.py", "CMD = ['python', '-m', 'tests.stubs.zens_stub']\n"),
            Sample("datafoundation/api/health.py", "PROXY = 'http://127.0.0.1:9/_proxy/mode'\n"),
        ]

    def allowed_examples(self) -> list[Sample]:
        return [
            Sample("datafoundation/bridge/client.py", "TOKEN = '/api/v1/oauth/token'\n"),
            Sample("datafoundation/connect/http.py", "STUB_COLUMNS = ['stub_name']\n"),
        ]


GUARDS: tuple[Guard, ...] = (
    DuckdbConnectGuard(),
    PostgresConnectGuard(),
    ZensClientGuard(),
    ErrorBodyGuard(),
    EngineSubstitutionGuard(),
    ResearchImportGuard(),
    SystemClockGuard(),
    RequestIdGuard(),
    TenantSettingGuard(),
    TestFacilityGuard(),
)


# -------------------------------------------- 扫描


def check_source(guard: Guard, sample: Sample) -> list[Violation]:
    return guard.check(sample.path, ast.parse(sample.source, filename=sample.path))


def production_files(root: Path = PACKAGE_ROOT) -> Iterable[tuple[str, ast.Module]]:
    server_dir = root.parent
    for file in sorted(root.rglob("*.py")):
        rel = file.relative_to(server_dir).as_posix()
        yield rel, ast.parse(file.read_text(encoding="utf-8"), filename=rel)


def scan(guard: Guard, root: Path = PACKAGE_ROOT) -> list[Violation]:
    found: list[Violation] = []
    for rel, tree in production_files(root):
        found.extend(guard.check(rel, tree))
    return found
