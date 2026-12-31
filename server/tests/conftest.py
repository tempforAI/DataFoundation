"""全部服务端测试共用的约定(17 §1.1、§2.2–§2.3;P1-02 建立,后续包只增不改约定)。

这里落实四件事,任何一件被绕过都等于闸门失效:

1. **单元测试禁网**:没有 `live` 标记的用例里,IPv4/IPv6 套接字连接与域名解析一律抛
   `NetworkBlockedError`(不是 `OSError` 的子类,业务代码里「捕获网络错误后降级」的分支吞不掉它,
   误连网络的用例直接失败,17 §2.2「隔离」)。
2. **注入时钟与固定种子**:`clock` 夹具给 `FrozenClock`;每个用例开始前全局 `random` 以
   20261216 播种,另给独立的 `rng` 夹具(17 §2.2;种子见 17 §9 B12)。
3. **标记**:`live`(要依赖容器)、`security`(安全用例)、`req("<文档号>:<编号>")`(证明的验收要点,
   17 §1.1 第 5 条)。`req` 的写法在收集阶段校验,写错整场失败。
4. **闸门模式**:环境变量 `DF_TEST_GATE=1` 时,任何跳过(含收集阶段跳过、夹具里跳过)与任何预期失败
   一律改判失败(17 §2.3「闸门模式下跳过一律改判失败」、00 §0.3 第 4 条)。
   `scripts/gate.sh` 总是带上它。

`DF_TEST_*` 只是测试变量,不进《14》总表,也不得出现在正式编排里(16:SEP-3.8)。
"""

from __future__ import annotations

import json
import os
import random
import re
import socket
from collections.abc import Callable, Generator
from typing import Any

import pytest

from tests.support.clock import FrozenClock

SEED = 20261216
GATE_ENV = "DF_TEST_GATE"
# 设了它时把 req 标记的反查表写到该路径(gate.sh phase/release 用)。
REQ_INDEX_ENV = "DF_REQ_INDEX"
REQ_PATTERN = re.compile(r"^\d{2}:\S+$")
_ORIGINAL_SKIPS_KEY = pytest.StashKey[int]()
# 依赖容器的连接串变量(由 scripts/test-deps.sh 写入被忽略的 deploy/.test-deps.env)。
LIVE_DSN_ENV = {
    "meta": "DF_TEST_META_PG_URL",  # 元数据库:pgvector/pgvector:pg16(17 §2.3)
    "pg16": "DF_TEST_SRC_PG16_URL",  # 源库 PostgreSQL 16
    "pg12": "DF_TEST_SRC_PG12_URL",  # 源库 PostgreSQL 12(06 §2.4 最低支持版本)
    "mysql": "DF_TEST_SRC_MYSQL_URL",  # 源库 MySQL 8.4
    "mssql": "DF_TEST_SRC_MSSQL_URL",  # 源库 SQL Server 2022 开发者版(17 §9 B7)
}


def gate_mode() -> bool:
    return os.environ.get(GATE_ENV) == "1"


class NetworkBlockedError(RuntimeError):
    """单元测试里出现了网络访问。刻意不继承 OSError,见文件头第 1 条。"""


# ---------------------------------------------------------------- 标记登记与校验

MARKERS = (
    "live: 需要依赖容器(deploy/docker-compose.test-deps.yml)的集成用例;"
    "DF_TEST_GATE=1 时缺容器 = 失败(17 §2.3)",
    "security: 安全用例(《07》附录 A、令牌校验集等,17 §2.6),用 -m security 选出",
    'req(id): 本用例证明的验收要点,写「文档号:编号」,如 req("07:D-06")(17 §1.1 第 5 条)',
)


def pytest_configure(config: pytest.Config) -> None:
    # 每个 Config 独立计数,避免 pytester 同进程内层会话串数。
    config.stash[_ORIGINAL_SKIPS_KEY] = 0
    # 标记在这里登记(而不是 pyproject),这样任何加载本 conftest 的会话(含 pytester 里的内层会话)
    # 都按同一套标记与 --strict-markers 校验。
    for line in MARKERS:
        config.addinivalue_line("markers", line)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    problems: list[str] = []
    for item in items:
        for mark in item.iter_markers(name="req"):
            if len(mark.args) != 1 or mark.kwargs or not isinstance(mark.args[0], str):
                problems.append(f'{item.nodeid}: req 只接受一个字符串参数,如 req("07:D-06")')
            elif not REQ_PATTERN.match(mark.args[0]):
                problems.append(f"{item.nodeid}: req 写法应为「文档号:编号」,实际 {mark.args[0]!r}")
        if gate_mode() and any(True for _ in item.iter_markers(name="xfail")):
            problems.append(f"{item.nodeid}: 闸门模式下不允许 xfail(17 §8.1,00 §7 第 14 条)")
    if problems:
        raise pytest.UsageError("测试标记不合规:\n  " + "\n  ".join(problems))
    index_path = os.environ.get(REQ_INDEX_ENV, "")
    if index_path:
        _write_req_index(index_path, items)


def _write_req_index(path: str, items: list[pytest.Item]) -> None:
    """期闸门报告的「验收要点 → 用例」反查表(17-11、17 §8.4);只写编号与用例节点名。"""
    index: dict[str, list[str]] = {}
    for item in items:
        for mark in item.iter_markers(name="req"):
            index.setdefault(str(mark.args[0]), []).append(item.nodeid)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(dict(sorted(index.items())), handle, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------- 闸门模式:跳过改判失败


def _gate_reason(rep: pytest.TestReport | pytest.CollectReport) -> str:
    longrepr = rep.longrepr
    if isinstance(longrepr, tuple) and len(longrepr) == 3:
        return str(longrepr[2])
    return str(longrepr)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    rep = yield
    if gate_mode() and rep.skipped:
        if not hasattr(rep, "wasxfail"):
            item.config.stash[_ORIGINAL_SKIPS_KEY] = (
                item.config.stash.get(_ORIGINAL_SKIPS_KEY, 0) + 1
            )
        kind = "预期失败" if hasattr(rep, "wasxfail") else "跳过"
        rep.outcome = "failed"
        rep.longrepr = f"闸门模式(DF_TEST_GATE=1)下{kind}判为失败(17 §2.3):{_gate_reason(rep)}"
        if hasattr(rep, "wasxfail"):
            del rep.wasxfail
    return rep


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(
    collector: pytest.Collector,
) -> Generator[None, pytest.CollectReport, pytest.CollectReport]:
    rep = yield
    if gate_mode() and rep.skipped:
        if not hasattr(rep, "wasxfail"):
            collector.config.stash[_ORIGINAL_SKIPS_KEY] = (
                collector.config.stash.get(_ORIGINAL_SKIPS_KEY, 0) + 1
            )
        rep.outcome = "failed"
        rep.longrepr = (
            f"闸门模式(DF_TEST_GATE=1)下收集阶段跳过判为失败(17 §2.3):{_gate_reason(rep)}"
        )
    return rep


def pytest_terminal_summary(terminalreporter: Any) -> None:
    """保留原机读汇总,另报原跳过转换次数,供 gate.sh 单列真实跳过数(17:17-01)。"""
    stats = terminalreporter.stats

    def count(key: str) -> int:
        return len(stats.get(key, []))

    terminalreporter.write_line(
        "DF-PYTEST-SUMMARY passed={} failed={} skipped={} errors={} "
        "xfailed={} xpassed={} gate={}".format(
            count("passed"),
            count("failed"),
            count("skipped"),
            count("error"),
            count("xfailed"),
            count("xpassed"),
            "1" if gate_mode() else "0",
        )
    )
    # 独立补充行,不改原汇总协议;读取实际终端所属会话的计数。
    converted = terminalreporter.config.stash.get(_ORIGINAL_SKIPS_KEY, 0) if gate_mode() else 0
    terminalreporter.write_line(f"DF-PYTEST-ORIGINAL-SKIPS converted={converted}")


# ---------------------------------------------------------------- 禁网


def _blocked(*_args: object, **_kwargs: object) -> None:
    raise NetworkBlockedError("单元测试禁止网络访问;需要真实依赖的用例请标 live(17 §2.2)")


_INET = (socket.AF_INET, socket.AF_INET6)


@pytest.fixture(autouse=True)
def _block_network(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.node.get_closest_marker("live") is not None:
        return
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def guarded_connect(self: socket.socket, address: Any) -> None:
        if self.family in _INET:
            _blocked()
        original_connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: Any) -> int:
        if self.family in _INET:
            _blocked()
        return original_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(socket, "getaddrinfo", _blocked)
    monkeypatch.setattr(socket, "gethostbyname", _blocked)
    monkeypatch.setattr(socket, "gethostbyname_ex", _blocked)


# ---------------------------------------------------------------- 时钟与随机数


@pytest.fixture(autouse=True)
def _seed_random() -> None:
    random.seed(SEED)


@pytest.fixture
def rng() -> random.Random:
    return random.Random(SEED)  # noqa: S311 -- 测试数据用的可复现随机数,不涉及密码学


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock()


# ---------------------------------------------------------------- 依赖容器


@pytest.fixture
def live_dsn(request: pytest.FixtureRequest) -> Callable[[str], str]:
    """按名字取依赖容器连接串;只给 `live` 用例用。缺变量时跳过,闸门模式下由上面的钩子改判失败。"""
    if request.node.get_closest_marker("live") is None:
        pytest.fail("live_dsn 只能在标了 live 的用例里使用(17 §2.3)")

    def get(name: str) -> str:
        env = LIVE_DSN_ENV.get(name)
        if env is None:
            pytest.fail(f"未知的依赖容器名 {name!r},可选:{sorted(LIVE_DSN_ENV)}")
        value = os.environ.get(env, "")
        if not value:
            pytest.skip(f"依赖容器未就绪:缺 {env}(先运行 scripts/test-deps.sh up)")
        return value

    return get
