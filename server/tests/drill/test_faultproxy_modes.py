"""故障代理的纯逻辑部分:模式解析与 flaky 的失败排布(《16》§6.4 R5 第 3 条、§6.5)。"""

from __future__ import annotations

import importlib.util
import os
import sys
from types import ModuleType

import pytest

PATH = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "scripts", "drill", "faultproxy.py")
)


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("faultproxy", PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("faultproxy", mod)
    spec.loader.exec_module(mod)
    return mod


fp = load()


@pytest.mark.parametrize(
    "mode",
    [
        "normal",
        "down",
        "blackhole",
        "slow:20",
        "slow:0.5",
        "huge",
        "garbage",
        "err500",
        "redirect",
        "unauth",
        "flaky:50",
        "flaky:0",
        "flaky:100",
    ],
)
def test_known_modes_parse(mode: str) -> None:
    assert fp.parse_mode(mode) == mode


@pytest.mark.parametrize("mode", ["", "slow", "slow:x", "flaky:101", "flaky:-1", "chaos", "NORMAL"])
def test_unknown_modes_rejected(mode: str) -> None:
    with pytest.raises(ValueError):
        fp.parse_mode(mode)


def test_flaky_50_alternates_and_never_fails_five_in_a_row() -> None:
    """R5 第 3 条:flaky:50 一半失败、成功失败交替,不出现连续 5 次失败(只能靠比例条件打开熔断)。"""
    seq = [fp.flaky_fails(i, 50) for i in range(100)]
    assert sum(seq) == 50
    assert all(seq[i] != seq[i + 1] for i in range(99))


@pytest.mark.parametrize("percent", [0, 10, 25, 33, 50, 75, 100])
def test_flaky_rate_is_exact_over_100(percent: int) -> None:
    assert sum(fp.flaky_fails(i, percent) for i in range(100)) == percent


def test_state_counts_per_mode_and_peak() -> None:
    state = fp.State()
    state.enter()
    state.enter()
    state.leave()
    state.mode = "slow:1"
    state.enter()
    stats = state.stats()
    assert stats["counts"] == {"normal": 2, "slow:1": 1}
    assert (stats["inflight"], stats["inflight_peak"], stats["total"]) == (2, 2, 3)
    state.reset()
    assert state.stats()["counts"] == {} and state.stats()["inflight_peak"] == 2
