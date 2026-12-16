"""样例主程序桩的全部响应通过 contract-tests(17 §5.1 保真第 1 条,验收 17:17-08)。

桩作为 zens 一方:生产方报文严格匹配样例,消费方对原样、注入未知键、去掉可选键三种变体给出约定结论。
「未覆盖」在这里视同失败(17 §4:闸门里未覆盖 = 失败)。
"""

from __future__ import annotations

import importlib.util
import os
import sys
from types import ModuleType
from typing import Any

import pytest

from tests.contract import zens_stub_adapter
from tests.contract.stub_scenarios import ROOT


def _validate() -> ModuleType:
    tools = os.path.join(ROOT, "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    spec = importlib.util.spec_from_file_location("contract_validate", os.path.join(tools, "validate.py"))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.req("17:17-08")
@pytest.mark.parametrize("role", ["producer", "consumer"])
def test_stub_passes_contract_tests(role: str, capsys: pytest.CaptureFixture[str]) -> None:
    validate = _validate()
    counts: dict[str, Any] = validate.run(ROOT, "zens", zens_stub_adapter, (role,))
    printed = capsys.readouterr().out
    assert counts["failed"] == 0 and counts["not_covered"] == 0, printed
    # 两种角色合计要覆盖 cases.json 里 zens 一方的全部用例(防止「没跑到」也算过)
    expected = sum(
        len(c["files"]) for c in validate.load_cases(ROOT)["cases"] if c[role] == "zens"
    )
    assert counts["passed"] == expected


@pytest.mark.req("17:17-08")
def test_broken_stub_is_caught(capsys: pytest.CaptureFixture[str]) -> None:
    """反例:桩若多回一个键、或什么都接受,运行器必须判失败——证明上面的「全过」不是空转。"""
    validate = _validate()

    class Broken:
        @staticmethod
        def produce(case: dict[str, Any], rel: str) -> dict[str, Any]:
            msg = zens_stub_adapter.produce(case, rel)
            if isinstance(msg.get("body"), dict):
                msg["body"]["x_extra"] = 1
            return msg

        @staticmethod
        def consume(case: dict[str, Any], rel: str, msg: dict[str, Any]) -> dict[str, Any]:
            return {"accepted": True}

    counts = validate.run(ROOT, "zens", Broken, ("producer", "consumer"))
    capsys.readouterr()
    assert counts["failed"] > 40
