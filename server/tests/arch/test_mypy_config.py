"""mypy 配置守卫(17 §2.1 类型检查结论;17:17-03)。

守住三件事:期一安全关键模块按 strict 检查、其余模块不允许无类型函数、`ignore_missing_imports`
只出现在清单列出的第三方模块上(不允许全局忽略,也不允许忽略本仓库自己的模块)。
最后一条用例真跑一次 mypy,证明「strict 模块里的松散写法会被抓到」不是纸面配置。
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from mypy import api as mypy_api

SERVER = Path(__file__).resolve().parents[2]
PYPROJECT = SERVER / "pyproject.toml"
SAFETY_CRITICAL = {"bridge", "policy", "gateway", "actions", "connect", "engine"}
# 清单:缺类型的第三方模块。新增一项要同时说明为什么(随依赖锁文件评审,17 §2.1 第 4 条)。
# croniter(P1-05):08 §8.1 指定的 cron 库,上游不带 py.typed,也没有维护中的类型存根包。
IGNORE_MISSING_ALLOWED = {
    "asyncpg",
    "asyncpg.*",
    "pymysql",
    "pymysql.*",
    "croniter",
    "croniter.*",
}


def _mypy_config() -> dict[str, object]:
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    config = data["tool"]["mypy"]
    assert isinstance(config, dict)
    return config


def _overrides() -> list[dict[str, object]]:
    overrides = _mypy_config().get("overrides", [])
    assert isinstance(overrides, list)
    return overrides


def _modules(override: dict[str, object]) -> set[str]:
    modules = override["module"]
    if isinstance(modules, str):
        return {modules}
    assert isinstance(modules, list)
    return {str(m) for m in modules}


@pytest.mark.req("17:17-03")
def test_safety_critical_modules_are_strict() -> None:
    strict = set().union(*(_modules(o) for o in _overrides() if o.get("strict") is True))
    assert strict == {f"datafoundation.{m}.*" for m in SAFETY_CRITICAL}


@pytest.mark.req("17:17-03")
def test_all_modules_disallow_untyped_defs() -> None:
    config = _mypy_config()
    assert config.get("disallow_untyped_defs") is True
    assert "ignore_missing_imports" not in config, "不允许全局 ignore_missing_imports"
    assert config.get("plugins") == ["pydantic.mypy"]


@pytest.mark.req("17:17-03")
def test_ignore_missing_imports_only_on_listed_modules() -> None:
    ignored: set[str] = set()
    for override in _overrides():
        if override.get("ignore_missing_imports"):
            ignored |= _modules(override)
    assert ignored <= IGNORE_MISSING_ALLOWED, (
        f"清单外的忽略:{sorted(ignored - IGNORE_MISSING_ALLOWED)}"
    )
    assert not any(m.startswith("datafoundation") for m in ignored)


@pytest.mark.req("17:17-03")
def test_strict_mode_catches_loose_code_in_safety_module(tmp_path: Path) -> None:
    """在 tmp 里造一个同名的 gateway 包,用仓库的 mypy 配置检查松散写法,必须报错。

    注:mypy 2.x 的缺省已经覆盖 strict 的大部分检查(缺泛型参数、不显式导出等),
    所以期一实际上全包都接近 strict,比 17 §2.1 第 3 条的要求更严,不影响结论。
    """
    pkg = tmp_path / "datafoundation" / "gateway"
    pkg.mkdir(parents=True)
    (tmp_path / "datafoundation" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    loose = (
        "from typing import Any\n\n\n"
        "def rows(x: list) -> dict:\n    return {}\n\n\n"
        "def passthrough(x: Any) -> int:\n    return x\n\n\n"
        "def untyped(x):\n    return x\n"
    )
    (pkg / "loose.py").write_text(loose, encoding="utf-8")
    stdout, _stderr, status = mypy_api.run(
        [
            "--config-file",
            str(PYPROJECT),
            "--no-incremental",
            "--cache-dir",
            str(tmp_path / ".mypy_cache"),
            str(pkg / "loose.py"),
        ]
    )
    assert status == 1
    for code in ("[type-arg]", "[no-any-return]", "[no-untyped-def]"):
        assert code in stdout, f"严格模式没有抓到 {code}:\n{stdout}"
