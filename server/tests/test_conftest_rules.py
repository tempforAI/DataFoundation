"""验证 tests/conftest.py 的约定确实生效(17 §2.2–§2.3;17:17-02 的「闸门模式下跳过判失败」)。

每个用例用 pytester 起一个内层 pytest 会话,内层加载与本仓库相同的 conftest 源码,
断言内层的结果计数;这样守住的是「约定本身」,而不是某个具体业务用例。
"""

from __future__ import annotations

from pathlib import Path

import pytest

CONFTEST_SOURCE = (Path(__file__).parent / "conftest.py").read_text(encoding="utf-8")

LIVE_TEST = """
import pytest

@pytest.mark.live
def test_needs_meta_db(live_dsn):
    live_dsn("meta")
"""


@pytest.fixture
def inner(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> pytest.Pytester:
    pytester.makeconftest(CONFTEST_SOURCE)
    pytester.makeini("[pytest]\nasyncio_default_fixture_loop_scope = function\n")
    for name in ("DF_TEST_GATE", "DF_TEST_META_PG_URL"):
        monkeypatch.delenv(name, raising=False)
    return pytester


@pytest.mark.req("17:17-02")
def test_live_without_containers_skips_outside_gate(inner: pytest.Pytester) -> None:
    inner.makepyfile(LIVE_TEST)
    result = inner.runpytest_inprocess("-p", "no:cacheprovider")
    result.assert_outcomes(skipped=1)


@pytest.mark.req("17:17-02")
def test_live_without_containers_fails_in_gate_mode(
    inner: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DF_TEST_GATE", "1")
    inner.makepyfile(LIVE_TEST)
    result = inner.runpytest_inprocess("-p", "no:cacheprovider")
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*闸门模式(DF_TEST_GATE=1)下跳过判为失败*DF_TEST_META_PG_URL*"])


@pytest.mark.req("17:17-02")
def test_explicit_skips_fail_in_gate_mode(
    inner: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DF_TEST_GATE", "1")
    inner.makepyfile(
        """
import pytest

@pytest.mark.skip(reason="暂时不跑")
def test_marked_skip():
    pass

@pytest.fixture
def needs_something():
    pytest.skip("夹具里跳过")

def test_runtime_skip():
    pytest.skip("运行时跳过")

def test_fixture_skip(needs_something):
    pass
"""
    )
    result = inner.runpytest_inprocess("-p", "no:cacheprovider")
    # 标记跳过与夹具里跳过发生在准备阶段,pytest 把准备阶段的失败计为 error;三条都不再是 skipped。
    result.assert_outcomes(failed=1, errors=2)


@pytest.mark.req("17:17-02")
def test_collection_skip_fails_in_gate_mode(
    inner: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DF_TEST_GATE", "1")
    inner.makepyfile(
        """
import pytest
pytest.skip("整个模块跳过", allow_module_level=True)

def test_never():
    pass
"""
    )
    result = inner.runpytest_inprocess("-p", "no:cacheprovider")
    result.assert_outcomes(errors=1)
    assert result.ret != 0


def test_xfail_is_rejected_in_gate_mode(
    inner: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DF_TEST_GATE", "1")
    inner.makepyfile(
        """
import pytest

@pytest.mark.xfail(reason="已知问题")
def test_known_bad():
    assert False
"""
    )
    result = inner.runpytest_inprocess("-p", "no:cacheprovider")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*闸门模式下不允许 xfail*"])


def test_req_marker_format_is_enforced(inner: pytest.Pytester) -> None:
    inner.makepyfile(
        """
import pytest

@pytest.mark.req("D-06")
def test_missing_doc_number():
    pass
"""
    )
    result = inner.runpytest_inprocess("-p", "no:cacheprovider")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*req 写法应为「文档号:编号」*"])


def test_unknown_marker_is_rejected(inner: pytest.Pytester) -> None:
    inner.makepyfile(
        """
import pytest

@pytest.mark.slow
def test_x():
    pass
"""
    )
    result = inner.runpytest_inprocess("-p", "no:cacheprovider", "--strict-markers")
    assert result.ret != 0


def test_network_is_blocked_only_outside_live(inner: pytest.Pytester) -> None:
    inner.makepyfile(
        """
import socket
import pytest

AT_IMPORT = socket.socket.connect

def test_unit_cannot_connect():
    with pytest.raises(Exception) as info:
        socket.create_connection(("192.0.2.1", 80), timeout=0.1)
    assert type(info.value).__name__ == "NetworkBlockedError"
    assert not isinstance(info.value, OSError)
    with pytest.raises(Exception) as info2:
        socket.getaddrinfo("example.com", 443)
    assert type(info2.value).__name__ == "NetworkBlockedError"

@pytest.mark.live
def test_live_is_not_patched():
    assert socket.socket.connect is AT_IMPORT
"""
    )
    result = inner.runpytest_inprocess("-p", "no:cacheprovider")
    result.assert_outcomes(passed=2)


def test_live_dsn_refused_in_unit_test(inner: pytest.Pytester) -> None:
    inner.makepyfile(
        """
def test_unit_uses_live_dsn(live_dsn):
    pass
"""
    )
    result = inner.runpytest_inprocess("-p", "no:cacheprovider")
    result.assert_outcomes(errors=1)


def test_summary_line_is_printed(inner: pytest.Pytester) -> None:
    inner.makepyfile("def test_ok():\n    pass\n")
    result = inner.runpytest_inprocess("-p", "no:cacheprovider")
    result.stdout.fnmatch_lines(["DF-PYTEST-SUMMARY passed=1 failed=0 skipped=0 errors=0*"])


def test_clock_and_rng_are_deterministic(inner: pytest.Pytester) -> None:
    inner.makepyfile(
        """
import random
from datetime import UTC, datetime

def test_clock(clock):
    assert clock.now() == datetime(2026, 12, 16, tzinfo=UTC)
    clock.advance(seconds=90)
    assert clock.now() == datetime(2026, 12, 16, 0, 1, 30, tzinfo=UTC)

def test_rng_a(rng):
    assert rng.random() == random.Random(20261216).random()

def test_global_seed():
    assert random.random() == random.Random(20261216).random()
"""
    )
    result = inner.runpytest_inprocess("-p", "no:cacheprovider")
    result.assert_outcomes(passed=3)
