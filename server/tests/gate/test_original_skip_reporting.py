"""Original skip counts remain visible after the real gate converts skips to failures.

Only fresh ordinary pytest fixtures run here.  Every child loads a byte-for-byte
copy of the repository conftest; the real gate is sourced in function-only mode.
No full gate, business fixture, service, container, or external record is used.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SERVER = ROOT / "server"
pytestmark = pytest.mark.req("17:17-01")

_RUNTIME_SKIP = (
    "import pytest\n\n"
    "def test_ordinary_runtime_skip():\n"
    "    pytest.skip('ordinary call-phase fixture')\n"
)
_SETUP_SKIP = (
    "import pytest\n\n"
    "@pytest.fixture\n"
    "def ordinary_setup():\n"
    "    pytest.skip('ordinary setup-phase fixture')\n\n"
    "def test_ordinary_setup_skip(ordinary_setup):\n"
    "    assert ordinary_setup is None\n"
)
_MODULE_SKIP = (
    "import pytest\npytest.skip('ordinary module collector fixture', allow_module_level=True)\n"
)
_TWO_SKIPS = (
    "import pytest\n\n"
    "def test_ordinary_first_skip():\n"
    "    pytest.skip('ordinary first call-phase fixture')\n\n"
    "def test_ordinary_second_skip():\n"
    "    pytest.skip('ordinary second call-phase fixture')\n"
)
_SUCCESS_CASE_SOURCE = "def test_ordinary_pass():\n    assert 2 + 2 == 4\n"
_FAIL = "def test_ordinary_failure():\n    assert 2 + 2 == 5\n"

# Only the original layer/step/summary functions run.  Their state and files are
# redirected to this test's own temporary project before any step is invoked.
# Child exit codes are ordinary sidecars, never fabricated framework log lines.
_DRIVER = r"""
export DF_GATE_SOURCE_ONLY=1
source "$1"
ROOT="$2"
OUT="$ROOT/.gate-out"
LOGS="$OUT/logs"
MODE=c70-original-skips
fixture_gate="$3"
fixture_python="$4"
fixture_group="$5"
fixture_legacy="$6"
shift 6
export DF_TEST_GATE="$fixture_gate"
mkdir -p "$LOGS"
layer L1 "Ordinary original-skip reporting fixtures"
fixture_pytest_command() {
  "$fixture_python" -m pytest -q -ra --tb=short -p no:cacheprovider \
    --confcutdir="$ROOT" --rootdir="$ROOT" -c "$ROOT/pytest.ini" "$1"
}
run_fixture_pytest() {
  local target="$1" rc
  if [[ "$fixture_legacy" == 1 ]]; then
    fixture_pytest_command "$target" >"$ROOT/$target.raw" 2>&1
    rc=$?
    sed '/^DF-PYTEST-ORIGINAL-SKIPS /d' "$ROOT/$target.raw"
  else
    fixture_pytest_command "$target"
    rc=$?
  fi
  printf '%s\n' "$rc" >"$ROOT/$target.exit"
  return "$rc"
}
run_fixture_group() {
  local target rc=0
  for target in "$@"; do
    run_fixture_pytest "$target" || rc=1
  done
  return "$rc"
}
if [[ "$fixture_group" == 1 ]]; then
  step L1 "ordinary pytest sessions" run_fixture_group "$@"
else
  for target in "$@"; do
    step L1 "$target" run_fixture_pytest "$target"
  done
fi
summary
"""


def _run_layer(
    tmp_path: Path,
    sources: dict[str, str],
    *,
    gate: bool = True,
    group: bool = False,
    legacy: bool = False,
) -> subprocess.CompletedProcess[str]:
    project = tmp_path / "ordinary-project"
    project.mkdir()
    (project / "conftest.py").write_text(
        (SERVER / "tests" / "conftest.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (project / "pytest.ini").write_text(
        "[pytest]\naddopts = --strict-markers --strict-config\nxfail_strict = true\n",
        encoding="utf-8",
    )
    for name, source in sources.items():
        (project / name).write_text(source, encoding="utf-8")
    # Do not inherit gate indices, live-service addresses, credentials, pytest
    # options, or third-party plugin state from the caller's environment.
    env = {
        "PATH": os.defpath,
        "PYTHONPATH": str(SERVER),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "LC_ALL": "C.UTF-8",
    }
    return subprocess.run(
        [
            "bash",
            "-c",
            _DRIVER,
            "c70-original-skips",
            str(ROOT / "scripts" / "gate.sh"),
            str(project),
            "1" if gate else "0",
            sys.executable,
            "1" if group else "0",
            "1" if legacy else "0",
            *sources,
        ],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )


def _assert_layer(
    result: subprocess.CompletedProcess[str],
    tmp_path: Path,
    *,
    passed_steps: int,
    failed_steps: int,
    skips: int,
) -> None:
    output = result.stdout + result.stderr
    tsv_path = tmp_path / "ordinary-project" / ".gate-out" / "summary.tsv"
    rows = tsv_path.read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1, output
    assert rows[0].split("\t") == [
        "L1",
        str(passed_steps),
        str(failed_steps),
        str(skips),
        "",
    ], output
    console_rows = re.findall(
        r"^\s*L1\s+通过\s+([0-9]+)\s+失败\s+([0-9]+)\s+跳过\s+([0-9]+)\s*$",
        output,
        re.MULTILINE,
    )
    assert console_rows == [(str(passed_steps), str(failed_steps), str(skips))], output
    gate_summaries = re.findall(
        r"^DF-GATE-SUMMARY mode=c70-original-skips failed_steps=([0-9]+)$",
        output,
        re.MULTILINE,
    )
    assert gate_summaries == [str(failed_steps)], output
    assert result.returncode == (1 if failed_steps else 0), output


def _assert_session(
    tmp_path: Path,
    name: str,
    step_number: int,
    *,
    stats: tuple[int, int, int, int],
    converted: int,
    child_rc: int,
    gate: bool = True,
    session_index: int = 0,
    session_count: int = 1,
    legacy: bool = False,
) -> None:
    project = tmp_path / "ordinary-project"
    log_path = project / ".gate-out" / "logs" / f"{step_number:02d}-L1.log"
    log = log_path.read_text(encoding="utf-8")
    summaries = [line for line in log.splitlines() if line.startswith("DF-PYTEST-SUMMARY")]
    assert len(summaries) == session_count, log
    match = re.fullmatch(
        r"DF-PYTEST-SUMMARY passed=([0-9]+) failed=([0-9]+) skipped=([0-9]+) "
        r"errors=([0-9]+) xfailed=([0-9]+) xpassed=([0-9]+) gate=([01])",
        summaries[session_index],
    )
    assert match is not None, log
    actual = tuple(int(value) for value in match.groups())
    assert actual == (*stats, 0, 0, int(gate)), log
    markers = [line for line in log.splitlines() if line.startswith("DF-PYTEST-ORIGINAL-SKIPS")]
    if legacy:
        assert not markers and converted == 0, log
        raw = (project / f"{name}.raw").read_text(encoding="utf-8")
        stripped = "".join(
            line
            for line in raw.splitlines(keepends=True)
            if not line.startswith("DF-PYTEST-ORIGINAL-SKIPS ")
        )
        suffix = "跳过数非零:闸门不接受跳过(17 §8.1)\n"
        assert log == stripped + suffix, log
    else:
        assert len(markers) == session_count, log
        marker = re.fullmatch(
            r"DF-PYTEST-ORIGINAL-SKIPS converted=([0-9]+)", markers[session_index]
        )
        assert marker is not None, log
        assert int(marker.group(1)) == converted, log
    assert int((project / f"{name}.exit").read_text(encoding="utf-8")) == child_rc, log
    if converted:
        assert gate and child_rc != 0, log
        assert stats[2] == 0 and stats[1] + stats[3] == converted, log
        assert "判为失败" in log, log
    assert ("跳过数非零:闸门不接受跳过" in log) == bool(stats[2] + converted), log


@pytest.mark.parametrize(
    ("source", "failed", "errors", "child_rc"),
    [
        pytest.param(_RUNTIME_SKIP, 1, 0, 1, id="runtime"),
        pytest.param(_SETUP_SKIP, 0, 1, 1, id="setup"),
        pytest.param(_MODULE_SKIP, 0, 1, 2, id="module-collector"),
    ],
)
def test_original_skip_is_reported_after_strict_conversion(
    tmp_path: Path, source: str, failed: int, errors: int, child_rc: int
) -> None:
    result = _run_layer(tmp_path, {"test_ordinary.py": source})
    _assert_layer(result, tmp_path, passed_steps=0, failed_steps=1, skips=1)
    _assert_session(
        tmp_path,
        "test_ordinary.py",
        1,
        stats=(0, failed, 0, errors),
        converted=1,
        child_rc=child_rc,
    )


def test_two_original_skips_fail_one_step_and_are_counted_once_each(tmp_path: Path) -> None:
    result = _run_layer(tmp_path, {"test_two_skips.py": _TWO_SKIPS})
    _assert_layer(result, tmp_path, passed_steps=0, failed_steps=1, skips=2)
    _assert_session(
        tmp_path,
        "test_two_skips.py",
        1,
        stats=(0, 2, 0, 0),
        converted=2,
        child_rc=1,
    )


@pytest.mark.parametrize(
    ("source", "gate", "stats", "child_rc"),
    [
        pytest.param(_SUCCESS_CASE_SOURCE, True, (1, 0, 0, 0), 0, id="plain-pass"),
        pytest.param(_FAIL, True, (0, 1, 0, 0), 1, id="plain-failure"),
        pytest.param(_RUNTIME_SKIP, False, (0, 0, 1, 0), 0, id="non-gate-skip"),
    ],
)
def test_controls_do_not_inflate_original_skip_counts(
    tmp_path: Path,
    source: str,
    gate: bool,
    stats: tuple[int, int, int, int],
    child_rc: int,
) -> None:
    result = _run_layer(tmp_path, {"test_control.py": source}, gate=gate)
    failed_steps = int(child_rc != 0 or stats[2] != 0)
    _assert_layer(
        result,
        tmp_path,
        passed_steps=1 - failed_steps,
        failed_steps=failed_steps,
        skips=stats[2],
    )
    _assert_session(
        tmp_path,
        "test_control.py",
        1,
        stats=stats,
        converted=0,
        child_rc=child_rc,
        gate=gate,
    )


def test_layer_sums_real_sessions_without_carrying_session_state(tmp_path: Path) -> None:
    sources = {
        "test_first_skip.py": _RUNTIME_SKIP,
        "test_middle_pass.py": _SUCCESS_CASE_SOURCE,
        "test_later_skips.py": _TWO_SKIPS,
        "test_final_failure.py": _FAIL,
    }
    result = _run_layer(tmp_path, sources)
    _assert_layer(result, tmp_path, passed_steps=1, failed_steps=3, skips=3)
    expected = [
        ((0, 1, 0, 0), 1, 1),
        ((1, 0, 0, 0), 0, 0),
        ((0, 2, 0, 0), 2, 1),
        ((0, 1, 0, 0), 0, 1),
    ]
    for number, (name, (stats, converted, child_rc)) in enumerate(
        zip(sources, expected, strict=True), start=1
    ):
        _assert_session(
            tmp_path,
            name,
            number,
            stats=stats,
            converted=converted,
            child_rc=child_rc,
        )


def test_legacy_summary_keeps_its_real_final_skip_count(tmp_path: Path) -> None:
    # Remove only the added marker from actual ordinary non-gate pytest output.
    # All old framework summary values and the real child exit code are retained.
    result = _run_layer(tmp_path, {"test_legacy_skip.py": _RUNTIME_SKIP}, gate=False, legacy=True)
    _assert_layer(result, tmp_path, passed_steps=0, failed_steps=1, skips=1)
    _assert_session(
        tmp_path,
        "test_legacy_skip.py",
        1,
        stats=(0, 0, 1, 0),
        converted=0,
        child_rc=0,
        gate=False,
        legacy=True,
    )


def test_one_step_sums_two_real_pytest_sessions_without_double_failure(tmp_path: Path) -> None:
    sources = {
        "test_first_session.py": _RUNTIME_SKIP,
        "test_second_session.py": _RUNTIME_SKIP,
    }
    result = _run_layer(tmp_path, sources, group=True)
    _assert_layer(result, tmp_path, passed_steps=0, failed_steps=1, skips=2)
    for index, name in enumerate(sources):
        _assert_session(
            tmp_path,
            name,
            1,
            stats=(0, 1, 0, 0),
            converted=1,
            child_rc=1,
            session_index=index,
            session_count=2,
        )
