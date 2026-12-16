"""架构守卫用例:真实代码零违规、每条守卫的反例必被抓到、正例不误报(17 §2.1、00 §5.1)。"""

from __future__ import annotations

import re

import pytest

from tests.arch.guards import GUARDS, Guard, check_source, production_files, scan

GUARD_IDS = [g.id for g in GUARDS]
REQ_REF = re.compile(r"^\d{2}:\S+$")


def _with_reqs() -> list[object]:
    """每条守卫只挂它自己 refs 里的验收要点编号(反查表按守卫精确对应,17-11)。"""
    return [
        pytest.param(
            g,
            id=g.id,
            marks=[pytest.mark.req("17:17-09")]
            + [pytest.mark.req(r) for r in g.refs if REQ_REF.match(r) and r != "17:17-09"],
        )
        for g in GUARDS
    ]


@pytest.mark.parametrize("guard", _with_reqs())
def test_production_code_has_no_violations(guard: Guard) -> None:
    violations = scan(guard)
    assert violations == [], "\n".join(str(v) for v in violations)


@pytest.mark.req("17:17-09")
@pytest.mark.parametrize("guard", GUARDS, ids=GUARD_IDS)
def test_every_counterexample_is_caught(guard: Guard) -> None:
    samples = guard.counterexamples()
    assert samples, f"守卫 {guard.id} 没有反例(每条守卫必须自带一个必被抓到的反例)"
    for sample in samples:
        assert check_source(guard, sample), (
            f"守卫 {guard.id} 没抓到反例 {sample.path}:\n{sample.source}"
        )


@pytest.mark.parametrize("guard", GUARDS, ids=GUARD_IDS)
def test_allowed_examples_pass(guard: Guard) -> None:
    samples = guard.allowed_examples()
    assert samples, f"守卫 {guard.id} 没有正例(防止规则写成「一律报错」)"
    for sample in samples:
        assert check_source(guard, sample) == [], f"守卫 {guard.id} 误报正例 {sample.path}"


def test_guard_registry_is_well_formed() -> None:
    assert len(set(GUARD_IDS)) == len(GUARD_IDS)
    for guard in GUARDS:
        assert guard.id and guard.refs and guard.description


def test_scan_covers_all_sixteen_packages() -> None:
    """守卫扫的是真实包目录:02 §5.1 的 16 个包都在扫描范围里(包被挪走时守卫不会悄悄变成空扫)。"""
    scanned = {path.split("/")[1] for path, _ in production_files() if path.count("/") >= 2}
    expected = {
        "bridge",
        "tenancy",
        "policy",
        "gateway",
        "connect",
        "engine",
        "pipeline",
        "semantic",
        "ai",
        "actions",
        "dashboards",
        "openapi",
        "jobs",
        "store",
        "audit",
        "api",
    }
    assert expected <= scanned
