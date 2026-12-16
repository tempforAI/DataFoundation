"""闸门脚本自身有效(17 §1.1 第 3 条「检查本身要能失败」):每个脚本的自测在这里跑,并挂验收要点编号。

脚本都在仓库根的 scripts/ 与 web/scripts/,以子进程调用(脚本只用标准库或 node,不导入本包)。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SCRIPTS = REPO / "scripts"


def run(
    *args: str, cwd: Path = REPO, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(args),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, **(env or {})},
    )


def self_test(script: str) -> None:
    done = run(sys.executable, str(SCRIPTS / script), "--self-test")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "自测通过" in done.stdout


@pytest.mark.req("17:17-04")
@pytest.mark.req("15:V-19")
def test_license_scan_rejects_gpl_and_unknown_and_lists_lgpl_exception() -> None:
    self_test("check_licenses.py")


@pytest.mark.req("15:V-17")
def test_license_scan_writes_cyclonedx_sbom(tmp_path: Path) -> None:
    sbom = tmp_path / "sbom.json"
    done = run(sys.executable, str(SCRIPTS / "check_licenses.py"), "--sbom", str(sbom))
    assert done.returncode == 0, done.stdout[-2000:]
    data = json.loads(sbom.read_text(encoding="utf-8"))
    assert data["bomFormat"] == "CycloneDX"
    names = {c["name"] for c in data["components"]}
    assert {"duckdb", "sqlglot", "react", "antd"} <= names


@pytest.mark.req("16:16-03")
@pytest.mark.req("16:SEP-1.5")
@pytest.mark.req("16:SEP-1.6")
@pytest.mark.req("16:SEP-1.7")
@pytest.mark.req("16:SEP-1.8")
def test_separation_guard_catches_every_planted_violation() -> None:
    self_test("check_separation.py")


def test_separation_copy_mode_requires_zens_dir() -> None:
    done = run(sys.executable, str(SCRIPTS / "check_separation.py"), "copy")
    assert done.returncode == 2


@pytest.mark.req("16:16-07")
@pytest.mark.req("16:SEP-2.1")
@pytest.mark.req("16:SEP-3.4")
@pytest.mark.req("16:SEP-3.5")
@pytest.mark.req("16:SEP-3.8")
@pytest.mark.req("16:SEP-5.1")
def test_deploy_separation_catches_d1_to_d8() -> None:
    self_test("check_deploy_separation.py")


@pytest.mark.req("17:17-02")
@pytest.mark.req("16:SEP-3.8")
def test_env_check_rejects_test_variables_in_formal_config() -> None:
    self_test("check_env.py")


def test_version_lock_check_catches_drift() -> None:
    self_test("check_versions.py")


def test_docs_check_catches_missing_diagram_name_and_local_paths() -> None:
    self_test("check_docs.py")


def test_file_size_check_self_test() -> None:
    done = run(str(SCRIPTS / "check-file-size.sh"), "--self-test")
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.req("17:17-12")
@pytest.mark.parametrize(
    ("covered", "expected_rc"),
    [(90, 0), (89, 1)],
    ids=["exactly-90-passes", "below-90-fails"],
)
def test_coverage_threshold_uses_raw_fraction(
    tmp_path: Path, covered: int, expected_rc: int
) -> None:
    def entry(statements: int, hit: int) -> dict[str, object]:
        return {
            "summary": {
                "num_statements": statements,
                "covered_lines": hit,
                "num_branches": 0,
                "covered_branches": 0,
                "missing_lines": statements - hit,
            }
        }

    files = {
        f"datafoundation/{m}/x.py": entry(100, 100)
        for m in ("policy", "bridge", "actions", "connect")
    }
    files["datafoundation/gateway/x.py"] = entry(100, covered)
    report = tmp_path / "coverage.json"
    report.write_text(json.dumps({"files": files}), encoding="utf-8")
    done = run(sys.executable, str(SCRIPTS / "check_coverage.py"), str(report))
    assert done.returncode == expected_rc, done.stdout
    assert "剔除的文件" in done.stdout


def _node(script: str) -> None:
    if not (REPO / "web" / "node_modules").is_dir():
        pytest.fail("缺 web/node_modules:先运行 scripts/gate.sh setup")
    done = run("node", str(REPO / "web" / "scripts" / script), "--self-test")
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.req("13:13-02")
def test_web_arch_check_catches_all_seven_rules() -> None:
    _node("arch-check.mjs")


@pytest.mark.req("13:13-03")
def test_web_api_check_fails_on_stale_or_hand_edited_types() -> None:
    _node("api-check.mjs")


GATE_DRIVER = r"""
set -uo pipefail
DF_GATE_SOURCE_ONLY=1 source "$GATE"
OUT="$WORK"; LOGS="$WORK/logs"; mkdir -p "$LOGS"; MODE=test
layer A "A 层"
step A "成功的步骤" true
step A "失败的步骤" false
layer B "B 层"
step B "报了跳过的 pytest" bash -c 'echo "DF-PYTEST-SUMMARY passed=3 skipped=2 gate=1"'
step B "报了跳过的 vitest" bash -c 'echo "      Tests  4 passed | 1 skipped (5)"'
missing B "缺件" "没有 docker"
summary
"""


@pytest.mark.req("17:17-01")
def test_gate_counts_each_layer_and_fails_on_any_failure_or_skip(tmp_path: Path) -> None:
    done = run(
        "bash", "-c", GATE_DRIVER, env={"GATE": str(SCRIPTS / "gate.sh"), "WORK": str(tmp_path)}
    )
    assert done.returncode != 0
    assert "A    通过   1  失败   1  跳过   0" in done.stdout
    assert "B    通过   0  失败   3  跳过   3" in done.stdout
    assert "DF-GATE-SUMMARY mode=test failed_steps=4" in done.stdout


def test_gate_rejects_unknown_mode() -> None:
    assert run(str(SCRIPTS / "gate.sh"), "nonsense").returncode == 2
    assert run(str(SCRIPTS / "gate.sh"), "phase", "9").returncode == 2
