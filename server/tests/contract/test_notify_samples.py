"""站内通知协议样例 `contract-tests/v1.0/notify/`(P3-01)。

依据:03 §11.3;17 §4.3「站内通知」行、§4.5、§4.7。

证明三条验收要点对新样例成立:
- 17:17-05:新用例过结构检查,未知字段注入与请求严格例外对它们生效,三种典型实现缺陷在新用例上被抓到;
- 17:17-06:对新样例删字段、改类型、收紧占位符,`check_compat` 判失败;加可选字段判通过;
- 16:SEP-1.9:新样例过中立性扫描,往新样例里植入硬禁词会被抓到。

样例主程序桩作为 zens 一方全量跑样例由 test_zens_stub_contract.py 负责(17:17-08),
这里只看 notify 组。
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from tests.contract import zens_stub_adapter
from tests.contract.stub_scenarios import ROOT

NOTIFY = "v1.0/notify/"
REQUEST = NOTIFY + "notification-request.json"
RESPONSE = NOTIFY + "notification-response.json"
ERROR_422 = NOTIFY + "notification-error-422-validation_failed.json"
REPO = os.path.dirname(ROOT)


def _load(name: str, path: str) -> ModuleType:
    # 工具脚本自己把 tools/ 放进 sys.path 以导入 matcher / validate;这里只按文件加载
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def validate() -> ModuleType:
    return _load("contract_validate", os.path.join(ROOT, "tools", "validate.py"))


@pytest.fixture(scope="module")
def compat() -> ModuleType:
    return _load("contract_check_compat", os.path.join(ROOT, "tools", "check_compat.py"))


def _notify_cases(validate: ModuleType) -> dict[str, dict[str, Any]]:
    return {c["id"]: c for c in validate.load_cases(ROOT)["cases"] if c["group"] == "notify"}


def _only_notify(adapter: Any) -> Any:
    """把适配器收窄到 notify 组:别的组记为未覆盖,运行器统计里单独看 notify 的结论。"""

    class Narrow:
        @staticmethod
        def produce(case: dict[str, Any], rel: str) -> dict[str, Any]:
            if case["group"] != "notify":
                raise NotImplementedError
            return dict(adapter.produce(case, rel))

        @staticmethod
        def consume(case: dict[str, Any], rel: str, msg: dict[str, Any]) -> dict[str, Any]:
            if case["group"] != "notify":
                raise NotImplementedError
            return dict(adapter.consume(case, rel, msg))

    return Narrow


# ---------------------------------------------------------------- 17:17-05


@pytest.mark.req("17:17-05")
def test_notify_cases_lint_and_cover_03_11_3(validate: ModuleType) -> None:
    assert validate.lint(ROOT) == []
    assert validate.manifest_problems(ROOT) == []
    cases = _notify_cases(validate)
    req = cases["notify.request"]
    assert req["endpoint"] == "POST /api/v1/open/notifications"
    # 03 §11.3「拒绝未知键」→ 请求严格例外;期三;
    # 协议仍是 1.0(范围 notify.send 在 1.0 的枚举里,03 §2.5、§3.1)
    assert req["strict_request"] is True and req["strict_reject_code"] == "bad_request"
    assert all(c["phase"] == 3 and c["since"] == "1.0" for c in cases.values())
    assert cases["notify.response"]["http_status"] == 202
    # 03 §11.3 表里每个字段至少一个反例,码一律 validation_failed
    invalid = {c["reject_detail"]["field"] for c in cases.values() if c["expect_reject"]}
    assert invalid == {"recipients", "title", "body", "entry", "path", "dedupe_key"}
    assert {c["reject_code"] for c in cases.values() if c["expect_reject"]} == {"validation_failed"}
    sample = json.loads(Path(ROOT, REQUEST).read_text(encoding="utf-8"))
    assert set(sample) == {"recipients", "title", "body", "entry", "path", "dedupe_key"}


@pytest.mark.req("17:17-05")
def test_stub_passes_notify_cases(validate: ModuleType, capsys: pytest.CaptureFixture[str]) -> None:
    counts = validate.run(ROOT, "zens", _only_notify(zens_stub_adapter), ("producer", "consumer"))
    printed = capsys.readouterr().out
    want = sum(
        len(c["files"])
        for c in _notify_cases(validate).values()
        for role in ("producer", "consumer")
        if c[role] == "zens"
    )
    assert counts["failed"] == 0, printed
    assert counts["passed"] == want == 11


@pytest.mark.req("17:17-05")
@pytest.mark.parametrize("side", ["zens", "extension"])
def test_reference_adapters_pass_notify(validate: ModuleType, side: str) -> None:
    ref = validate._reference_adapter(ROOT, side)
    counts = validate.run(ROOT, side, _only_notify(ref), ("producer", "consumer"))
    assert counts["failed"] == 0 and counts["passed"] > 0


@pytest.mark.req("17:17-05")
@pytest.mark.parametrize(
    ("broken", "role", "want"),
    [
        # 多发一个键:桩产出的 202 与两个错误体都要被抓
        ("extra_key", "producer", {"notify.response", "notify.error.validation_failed"}),
        # 什么都收:7 个反例全部被抓
        ("accept_all", "consumer", {"notify.request.invalid.title", "notify.request.invalid.body"}),
        # 请求严格例外放过未知键:notify.request 注入后必须 400 bad_request
        ("lenient_strict", "consumer", {"notify.request"}),
    ],
)
def test_defects_caught_on_notify(
    validate: ModuleType, capsys: pytest.CaptureFixture[str], broken: str, role: str, want: set[str]
) -> None:
    ref = validate._reference_adapter(ROOT, "zens", broken)
    counts = validate.run(ROOT, "zens", _only_notify(ref), (role,))
    printed = capsys.readouterr().out
    failed_ids = {line.split()[2] for line in printed.splitlines() if line.startswith("FAIL")}
    assert counts["failed"] > 0
    assert want <= failed_ids, printed


@pytest.mark.req("17:17-05")
def test_lenient_stub_caught_by_strict_request(
    validate: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    """真实桩换成「不拒绝未知键」的版本:notify.request 的注入变体必须判失败。

    依据 03 §11.3「拒绝未知键」。
    """

    def strip(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: strip(v) for k, v in value.items() if k != "x_contract_unknown"}
        return value

    class Lenient:
        @staticmethod
        def consume(case: dict[str, Any], rel: str, msg: dict[str, Any]) -> dict[str, Any]:
            return dict(zens_stub_adapter.consume(case, rel, {**msg, "body": strip(msg["body"])}))

    counts = validate.run(ROOT, "zens", _only_notify(Lenient), ("consumer",))
    printed = capsys.readouterr().out
    assert counts["failed"] == 1 and "FAIL consumer notify.request " in printed, printed


# ---------------------------------------------------------------- 17:17-06


def _copy(tmp_path: Path) -> tuple[str, str]:
    old, new = tmp_path / "old", tmp_path / "new"
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
    shutil.copytree(ROOT, old, ignore=ignore)
    shutil.copytree(ROOT, new, ignore=ignore)
    return str(old), str(new)


def _edit(root: str, rel: str, fn: Any) -> None:
    path = Path(root, rel)
    doc = json.loads(path.read_text(encoding="utf-8"))
    fn(doc)
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _next_patch(root: str) -> None:
    path = Path(root, "VERSION")
    major, minor, patch = path.read_text(encoding="utf-8").strip().split(".")
    path.write_text(f"{major}.{minor}.{int(patch) + 1}\n", encoding="utf-8")


def _add_priority(root: str) -> None:
    _edit(root, REQUEST, lambda d: d.update(priority="{{str}}"))

    def mark(doc: dict[str, Any]) -> None:
        case = next(c for c in doc["cases"] if c["id"] == "notify.request")
        case["optional"].append("/priority")

    _edit(root, "cases.json", mark)


MUTATIONS: list[tuple[str, Any, bool]] = [
    ("删字段", lambda r: _edit(r, REQUEST, lambda d: d.pop("dedupe_key")), False),
    ("删嵌套字段", lambda r: _edit(r, RESPONSE, lambda d: d.pop("duplicates")), False),
    ("改类型", lambda r: _edit(r, RESPONSE, lambda d: d.update(accepted="{{str}}")), False),
    (
        "收紧占位符",
        lambda r: _edit(r, ERROR_422, lambda d: d["error"].update(message="入口不存在")),
        False,
    ),
    ("加未标可选的字段", lambda r: _edit(r, REQUEST, lambda d: d.update(priority="x")), False),
    ("加可选字段", _add_priority, True),
]


@pytest.mark.req("17:17-06")
@pytest.mark.parametrize(("name", "mutate", "want_ok"), MUTATIONS, ids=[m[0] for m in MUTATIONS])
def test_check_compat_on_notify_samples(
    compat: ModuleType, tmp_path: Path, name: str, mutate: Any, want_ok: bool
) -> None:
    old, new = _copy(tmp_path)
    mutate(new)
    _next_patch(new)
    _, problems = compat.compare_sets(compat.SampleSet(old), compat.SampleSet(new))
    assert (not problems) is want_ok, problems
    if not want_ok:
        assert any("notify" in p for p in problems), problems


@pytest.mark.req("17:17-06")
def test_check_compat_previous_release_to_this(compat: ModuleType, tmp_path: Path) -> None:
    """发布流程本身(17 §4.7 第 2 条)。

    去掉 notify 组、VERSION 退回上一个 PATCH 当作旧集,与现在比必须通过。
    """
    old, new = _copy(tmp_path)
    shutil.rmtree(Path(old, NOTIFY))
    _edit(
        old,
        "cases.json",
        lambda d: d.update(cases=[c for c in d["cases"] if c["group"] != "notify"]),
    )
    major, minor, patch = Path(new, "VERSION").read_text(encoding="utf-8").strip().split(".")
    Path(old, "VERSION").write_text(f"{major}.{minor}.{int(patch) - 1}\n", encoding="utf-8")
    _, problems = compat.compare_sets(compat.SampleSet(old), compat.SampleSet(new))
    assert problems == []
    # 反过来:样例加了而 VERSION 没升 → 报错
    Path(new, "VERSION").write_text(Path(old, "VERSION").read_text(encoding="utf-8"), "utf-8")
    _, problems = compat.compare_sets(compat.SampleSet(old), compat.SampleSet(new))
    assert any("VERSION" in p for p in problems), problems


# ---------------------------------------------------------------- 16:SEP-1.9


@pytest.fixture(scope="module")
def neutrality() -> ModuleType:
    path = os.path.join(REPO, "scripts", "check_contract_neutrality.py")
    return _load("contract_neutrality", path)


@pytest.mark.req("16:SEP-1.9")
def test_notify_samples_are_neutral(neutrality: ModuleType) -> None:
    rules = neutrality.load_rules()
    assert neutrality.run(None, os.path.join(ROOT, "v1.0", "notify"), rules) == []
    assert neutrality.run(None, ROOT, rules) == []


@pytest.mark.req("16:SEP-1.9")
def test_planted_word_in_notify_sample_is_caught(neutrality: ModuleType, tmp_path: Path) -> None:
    rules = neutrality.load_rules()
    target = tmp_path / "notify"
    shutil.copytree(Path(ROOT, NOTIFY), target)
    path = target / "notification-request.json"
    clean = path.read_text(encoding="utf-8")
    for rule in rules:
        # 原样植入文本(与扫描器自测同法;走 JSON 序列化会把引号转义,改变了被扫的字节)
        path.write_text(clean + rule.example + "\n", encoding="utf-8")
        hits = neutrality.run(None, str(target), rules)
        assert any("notification-request.json" in h for h in hits), rule.word
