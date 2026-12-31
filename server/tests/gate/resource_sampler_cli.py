"""Exercise only the sampler CLI with a fixed local Docker-shaped command stub.

These ordinary tests never connect to Docker or create a socket. They establish
the public entry-point contract and report arithmetic, not target-host resources.
"""

from __future__ import annotations

import hashlib
import json
import os
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import TypedDict

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "measure-resources.sh"
SERVICES = ("df-server", "df-postgres", "df-worker")
IDS = tuple(letter * 64 for letter in ("a", "b", "c"))
PROJECT = "c75-owned-fixture"
RAW_SENTINEL = "C75_FIXED_PRIVATE_OUTPUT"
HEADERS = (
    "Sample",
    "Start (s)",
    "End (s)",
    "Interval (s)",
    "Schedule delay (s)",
    "df-server used (MiB)",
    "df-server shown limit (MiB)",
    "df-postgres used (MiB)",
    "df-postgres shown limit (MiB)",
    "df-worker used (MiB)",
    "df-worker shown limit (MiB)",
    "Same-round total (MiB)",
)
STUB = r"""
import json
import os
import stat
import sys
import time
from pathlib import Path

root = Path(__file__).resolve().parent.parent
scenario = json.loads((root / "scenario.json").read_text(encoding="utf-8"))
log = root / "calls.jsonl"
previous = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
args = sys.argv[1:]
prefix_ok = (
    len(args) >= 4
    and args[:3] == ["--host", "unix://" + scenario["socket"], "--config"]
)
config = Path(args[3]) if prefix_ok else root / "not-a-valid-config"
private = config.parent
try:
    info = private.lstat()
    config_ok = (
        private.parent == root / "out"
        and private.resolve(strict=True) == private
        and stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) == 0o700
        and not config.is_symlink()
        and config.is_dir()
        and config.stat().st_uid == os.geteuid()
        and stat.S_IMODE(config.stat().st_mode) == 0o700
        and not any(config.iterdir())
    )
except OSError:
    config_ok = False
env_ok = (
    set(os.environ) == {"PATH", "HOME", "TMPDIR", "LC_ALL", "LANG"}
    and os.environ.get("PATH") == scenario["path"]
    and os.environ.get("HOME") == str(private / "home")
    and os.environ.get("TMPDIR") == str(private / "tmp")
    and os.environ.get("LC_ALL") == "C"
    and os.environ.get("LANG") == "C"
)
cwd_ok = Path.cwd() == private
row = {"args": args, "prefix_ok": prefix_ok, "config_ok": config_ok,
       "env_ok": env_ok, "cwd_ok": cwd_ok}
with log.open("a", encoding="utf-8") as output:
    output.write(json.dumps(row, sort_keys=True) + "\n")
if not all((prefix_ok, config_ok, env_ok, cwd_ok)):
    print("C75_FIXED_PRIVATE_OUTPUT", file=sys.stderr)
    raise SystemExit(91)
index = len(previous)
cycle, slot = divmod(index, 7)
ids = ["a" * 64, "b" * 64, "c" * 64]
services = ["df-server", "df-postgres", "df-worker"]
mode = scenario["mode"]
if cycle >= len(scenario["samples"]):
    raise SystemExit(92)
if slot in (0, 1, 2, 4, 5, 6):
    number = slot if slot < 3 else slot - 4
    expected = [
        "ps", "--no-trunc",
        "--filter", "label=com.docker.compose.project=c75-owned-fixture",
        "--filter", "label=com.docker.compose.service=" + services[number],
        "--format", "{{.ID}}",
    ]
    if args[4:] != expected:
        raise SystemExit(93)
    if mode == "empty_id" and index == 0:
        raise SystemExit(0)
    if mode == "multiple_ids" and index == 0:
        print(ids[0] + "\n" + "d" * 64)
    elif mode == "duplicate_id" and index == 1:
        print(ids[0])
    elif mode == "changed_id" and index == 4:
        print("d" * 64)
    else:
        print(ids[number])
else:
    expected = [
        "stats", "--no-stream", "--no-trunc", "--format",
        "{{.ID}}\t{{.MemUsage}}", *ids,
    ]
    if args[4:] != expected:
        raise SystemExit(94)
    if mode == "wait_signal":
        ready = root / "ready.json"
        temporary = root / "ready.tmp"
        temporary.write_text(
            json.dumps({"pid": os.getpid(), "ppid": os.getppid()}), encoding="utf-8"
        )
        temporary.chmod(0o600)
        temporary.replace(ready)
        time.sleep(10)
        raise SystemExit(95)
    if mode == "cli_exit":
        print("C75_FIXED_PRIVATE_OUTPUT")
        print("C75_FIXED_PRIVATE_OUTPUT", file=sys.stderr)
        raise SystemExit(7)
    if mode == "cli_stderr":
        print("C75_FIXED_PRIVATE_OUTPUT", file=sys.stderr)
    if mode == "oversized":
        print("x" * 8193)
        raise SystemExit(0)
    used = list(scenario["samples"][cycle])
    returned_ids = list(ids)
    if mode == "unknown_id":
        returned_ids[0] = "d" * 64
    elif mode == "duplicate_stats":
        returned_ids[1] = ids[0]
    elif mode == "unknown_unit":
        used[0] = "1 QQ / 1 GiB"
    elif mode == "malformed_memory":
        used[0] = "C75_FIXED_PRIVATE_OUTPUT"
    elif mode == "zero_limit":
        used[0] = "1 MiB / 0 B"
    rows = [name + "\t" + value for name, value in zip(returned_ids, used, strict=True)]
    if mode == "missing_stats":
        rows = rows[:2]
    print("\n".join(rows))
"""


class Call(TypedDict):
    args: list[str]
    prefix_ok: bool
    config_ok: bool
    env_ok: bool
    cwd_ok: bool


@dataclass(frozen=True)
class Case:
    root: Path
    socket: Path
    output: Path
    env: dict[str, str]


def _require(condition: bool, code: str) -> None:
    if not condition:
        raise AssertionError(code)


def _source_digest() -> str:
    _require(SCRIPT.is_file() and not SCRIPT.is_symlink(), "C75 sampler entry must exist")
    _require(SCRIPT.resolve().is_relative_to(ROOT), "C75 source must remain in checkout")
    data = SCRIPT.read_bytes()
    _require(
        stat.S_IMODE(SCRIPT.stat().st_mode) == 0o755 and data.startswith(b"#!/bin/sh\n"),
        "C75 sampler must retain its real executable shell entry",
    )
    return hashlib.sha256(data).hexdigest()


@contextmanager
def _owned(tmp_path: Path) -> Iterator[Case]:
    before = _source_digest()
    parent = Path(os.environ["TMPDIR"])
    _require(
        parent.is_absolute()
        and parent.resolve(strict=True) == parent
        and parent == tmp_path.resolve(strict=True).parent.parent / "tmp"
        and not parent.is_relative_to(ROOT)
        and not ROOT.is_relative_to(parent)
        and parent.stat().st_uid == os.geteuid()
        and stat.S_IMODE(parent.stat().st_mode) == 0o700,
        "C75 cases require their private job temporary parent",
    )
    root = Path(tempfile.mkdtemp(prefix="c-", dir=parent))
    info = root.lstat()
    _require(
        root.resolve(strict=True) == root
        and stat.S_ISDIR(info.st_mode)
        and not root.is_symlink()
        and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) == 0o700,
        "C75 case root must be new and private",
    )
    try:
        for name in ("bin", "home", "tmp", "out"):
            (root / name).mkdir(mode=0o700)
        python = Path(sys.executable).resolve(strict=True)
        _require("\n" not in str(python), "C75 Python path must fit the fixed shebang")
        (root / "bin" / "python3").symlink_to(python)
        docker = root / "bin" / "docker"
        docker.write_text("#!" + str(python) + "\n" + STUB, encoding="utf-8")
        docker.chmod(0o700)
        socket = root / "s"
        _require(0 < len(os.fsencode(socket)) < 108, "C75 absent socket must fit Unix paths")
        env = {
            "PATH": str(root / "bin"),
            "HOME": str(root / "home"),
            "TMPDIR": str(root / "tmp"),
            "LANG": "C",
            "LC_ALL": "C",
            "DF_MEASURE_PROJECT": PROJECT,
            "DF_MEASURE_SOCKET": str(socket),
            "DF_MEASURE_SAMPLES": "1",
            "DOCKER_HOST": "C75_UNUSED_SENTINEL",
            "DOCKER_CONTEXT": "C75_UNUSED_SENTINEL",
            "HTTP_PROXY": "C75_UNUSED_SENTINEL",
            "DF_UNRELATED": "C75_UNUSED_SENTINEL",
        }
        yield Case(root, socket, root / "out" / "report.md", env)
    finally:
        _require(
            root.parent == parent
            and root.resolve(strict=True) == root
            and not root.is_symlink()
            and stat.S_IMODE(root.stat().st_mode) == 0o700
            and (root.stat().st_dev, root.stat().st_ino, root.stat().st_uid)
            == (info.st_dev, info.st_ino, info.st_uid)
            and shutil.rmtree.avoids_symlink_attacks,
            "C75 cleanup may remove only the same owned root",
        )
        shutil.rmtree(root)
        _require(not root.exists() and not root.is_symlink(), "C75 owned root must be removed")
        _require(_source_digest() == before, "C75 source must remain unchanged")


def _scenario(case: Case, mode: str = "normal", samples: list[list[str]] | None = None) -> None:
    values = samples or [["1 MiB / 1 GiB", "2 MiB / 512 MiB", "3 MiB / 1 GiB"]]
    payload = {
        "mode": mode,
        "samples": values,
        "socket": str(case.socket),
        "path": case.env["PATH"],
    }
    (case.root / "scenario.json").write_text(json.dumps(payload), encoding="utf-8")
    (case.root / "scenario.json").chmod(0o600)
    (case.root / "calls.jsonl").write_text("", encoding="utf-8")
    (case.root / "calls.jsonl").chmod(0o600)


def _invoke(
    case: Case, overrides: dict[str, str | None] | None = None, output: Path | None = None
) -> subprocess.CompletedProcess[bytes]:
    env = dict(case.env)
    for key, value in (overrides or {}).items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    before = {
        name: hashlib.sha256((case.root / name).read_bytes()).hexdigest()
        for name in ("bin/docker", "scenario.json")
    }
    try:
        result = subprocess.run(
            [str(SCRIPT), str(output or case.output)],
            cwd=case.root,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=25,
        )
    except subprocess.TimeoutExpired:
        raise AssertionError("C75 fixed command journey must finish within its bound") from None
    _require(
        all(
            hashlib.sha256((case.root / name).read_bytes()).hexdigest() == digest
            for name, digest in before.items()
        ),
        "C75 original stub inputs must be unchanged",
    )
    _require(
        not case.socket.exists() and not case.socket.is_symlink(),
        "C75 no socket may be created or used",
    )
    _require(
        not any((case.root / "tmp").iterdir())
        and all(
            not child.name.startswith(".df-measure-") for child in case.output.parent.iterdir()
        ),
        "C75 private sampler state must be removed",
    )
    _require(
        RAW_SENTINEL.encode() not in result.stdout + result.stderr,
        "C75 diagnostics must not echo private command output",
    )
    return result


def _calls(case: Case) -> list[Call]:
    raw = (case.root / "calls.jsonl").read_text(encoding="utf-8")
    _require(len(raw) <= 65536, "C75 fixed command log must be bounded")
    rows: list[Call] = [json.loads(line) for line in raw.splitlines()]
    _require(
        all(
            set(row) == {"args", "prefix_ok", "config_ok", "env_ok", "cwd_ok"}
            and isinstance(row["args"], list)
            and all(isinstance(item, str) for item in row["args"])
            and all((row["prefix_ok"], row["config_ok"], row["env_ok"], row["cwd_ok"]))
            for row in rows
        ),
        "C75 every call must target only the fixed private command contract",
    )
    return rows


def _error(result: subprocess.CompletedProcess[bytes], category: str, cli_rc: int = -1) -> None:
    _require(result.returncode == 1, "C75 invalid observation must fail")
    _require(result.stdout == b"", "C75 failed observation must not announce success")
    expected = f"DF_MEASURE_ERROR category={category} cli_rc={cli_rc}\n".encode()
    _require(result.stderr == expected, "C75 error must use only its fixed safe diagnostic")


def _missing_report(case: Case) -> None:
    _require(
        not case.output.exists()
        and not case.output.is_symlink()
        and not any(case.output.parent.iterdir()),
        "C75 failed observation must not publish a report or temporary output",
    )


def _report(case: Case, samples: int) -> tuple[list[list[Decimal]], dict[str, Decimal], Decimal]:
    info = case.output.lstat()
    _require(
        stat.S_ISREG(info.st_mode)
        and not case.output.is_symlink()
        and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) == 0o600,
        "C75 successful report must be a new private regular file",
    )
    text = case.output.read_text(encoding="utf-8")
    _require(
        text.startswith("# Standard tier 2 resident service memory samples\n")
        and all(name in text for name in SERVICES)
        and all(value not in text for value in (*IDS, PROJECT, str(case.root), RAW_SENTINEL)),
        "C75 report may expose only fixed service names and safe observations",
    )
    table = [
        [item.strip() for item in line.strip("|").split("|")]
        for line in text.splitlines()
        if line.startswith("|")
    ]
    _require(table[0] == list(HEADERS), "C75 sample headers must identify actual observations")
    data = [row for row in table if row and row[0].isdigit()]
    _require(len(data) == samples, "C75 report must contain only actual sample rounds")
    rows = [[Decimal(item) for item in row] for row in data]
    _require(all(len(row) == 12 for row in rows), "C75 each round must have all fixed columns")
    peaks = {row[0]: Decimal(row[1]) for row in table if len(row) == 2 and row[0] in SERVICES}
    _require(set(peaks) == set(SERVICES), "C75 all service peaks must be present")
    totals = [Decimal(row[1]) for row in table if row[0] == "Maximum same-round total"]
    _require(len(totals) == 1, "C75 maximum same-round total must be unique")
    return rows, peaks, totals[0]


def test_two_samples_report_real_timing_and_same_round_peak_without_a_daemon(
    tmp_path: Path,
) -> None:
    with _owned(tmp_path) as case:
        _scenario(
            case,
            samples=[
                ["0.5 GiB / 1 GiB", "134217728 B / 512 MiB", "32768 KiB / 1024 MiB"],
                ["67.108864 MB / 1 GiB", "0.25 GiB / 512 MiB", "16777.216 kB / 1024 MiB"],
            ],
        )
        result = _invoke(case, {"DF_MEASURE_SAMPLES": "2"})
        _require(result.returncode == 0, "C75 complete fixed observations must succeed")
        _require(
            result.stdout == b"DF_MEASURE_SUCCESS samples=2 services=3\n" and result.stderr == b"",
            "C75 success must use only the fixed numeric announcement",
        )
        calls = _calls(case)
        _require(len(calls) == 14, "C75 two rounds must use exactly fourteen scoped calls")
        rows, peaks, maximum = _report(case, 2)
        assert [row[0] for row in rows] == [1, 2]
        assert rows[0][1] == rows[0][3] == 0
        assert all(row[2] >= row[1] and row[4] >= 0 for row in rows)
        assert rows[1][1] >= rows[0][2] and rows[1][3] == rows[1][1] - rows[0][1]
        assert Decimal(1) <= rows[1][3] < Decimal(15)
        assert [rows[0][index] for index in (5, 7, 9, 11)] == [512, 128, 32, 672]
        assert [rows[1][index] for index in (5, 7, 9, 11)] == [64, 256, 16, 336]
        assert all([row[6], row[8], row[10]] == [1024, 512, 1024] for row in rows)
        assert peaks == {"df-server": 512, "df-postgres": 256, "df-worker": 32}
        assert maximum == 672 and sum(peaks.values()) == 800
        observed_ids = {
            item for row in calls if row["args"][4] == "stats" for item in row["args"][-3:]
        }
        report = {
            "samples": len(rows),
            "ps_calls": sum(row["args"][4] == "ps" for row in calls),
            "stats_calls": sum(row["args"][4] == "stats" for row in calls),
            "unique_ids": len(observed_ids),
            "peak_server_milli_mib": int(peaks["df-server"] * 1000),
            "peak_postgres_milli_mib": int(peaks["df-postgres"] * 1000),
            "peak_worker_milli_mib": int(peaks["df-worker"] * 1000),
            "peak_round_milli_mib": int(maximum * 1000),
            "sum_individual_peaks_milli_mib": int(sum(peaks.values()) * 1000),
            "output_mode": stat.S_IMODE(case.output.stat().st_mode),
            "interval_ms": int(rows[1][3] * 1000),
            "never_real_socket": int(not case.socket.exists() and not case.socket.is_symlink()),
        }
    report["owned_cleanup"] = int(not case.root.exists() and not case.root.is_symlink())
    print("C75_SAMPLE " + json.dumps(report, sort_keys=True, separators=(",", ":")))


def test_decimal_and_binary_units_remain_exact_in_mib(tmp_path: Path) -> None:
    with _owned(tmp_path) as case:
        _scenario(case, samples=[["1 KB / 1 TB", "1 GB / 1 TiB", "1 B / 1024 B"]])
        result = _invoke(case)
        _require(result.returncode == 0 and not result.stderr, "C75 known units must succeed")
        _require(len(_calls(case)) == 7, "C75 one round must use seven scoped calls")
        rows, peaks, maximum = _report(case, 1)
        expected = [Decimal(1000) / 1048576, Decimal(1000000000) / 1048576, Decimal(1) / 1048576]
        assert [rows[0][index] for index in (5, 7, 9)] == expected
        assert [rows[0][index] for index in (6, 8, 10)] == [
            Decimal(1000000000000) / 1048576,
            Decimal(1048576),
            Decimal(1024) / 1048576,
        ]
        assert list(peaks.values()) == expected
        assert maximum == sum(expected)


def test_missing_or_invalid_explicit_configuration_never_calls_the_stub(tmp_path: Path) -> None:
    cases: tuple[tuple[dict[str, str | None], str], ...] = (
        ({"DF_MEASURE_PROJECT": None}, "project"),
        ({"DF_MEASURE_PROJECT": "UPPER"}, "project"),
        ({"DF_MEASURE_SOCKET": None}, "socket_path"),
        ({"DF_MEASURE_SOCKET": "not-a-local-socket"}, "socket_path"),
        ({"DF_MEASURE_SAMPLES": None}, "sample_count"),
        ({"DF_MEASURE_SAMPLES": "0"}, "sample_count"),
        ({"DF_MEASURE_SAMPLES": "-1"}, "sample_count"),
        ({"DF_MEASURE_SAMPLES": "3601"}, "sample_count"),
        ({"DF_MEASURE_SAMPLES": "1.5"}, "sample_count"),
    )
    with _owned(tmp_path) as case:
        for overrides, category in cases:
            _scenario(case)
            _error(_invoke(case, overrides), category)
            _require(not _calls(case), "C75 invalid configuration must make no Docker call")
            _missing_report(case)


def test_existing_outputs_and_owned_links_are_preserved_without_calls(tmp_path: Path) -> None:
    with _owned(tmp_path) as case:
        _scenario(case)
        original = b"original owned report\n"
        case.output.write_bytes(original)
        case.output.chmod(0o600)
        identity = case.output.stat()
        _error(_invoke(case), "output_exists")
        _require(
            case.output.read_bytes() == original
            and case.output.stat().st_ino == identity.st_ino
            and not _calls(case),
            "C75 existing output must be unchanged without command calls",
        )
        case.output.unlink()
        target = case.root / "owned-target.md"
        target.write_bytes(original)
        target.chmod(0o600)
        case.output.symlink_to(target)
        _scenario(case)
        _error(_invoke(case), "output_exists")
        _require(
            case.output.is_symlink() and target.read_bytes() == original and not _calls(case),
            "C75 owned link and its target must be preserved without command calls",
        )


def test_empty_multiple_or_duplicate_scope_ids_never_start_stats(tmp_path: Path) -> None:
    with _owned(tmp_path) as case:
        for mode, count in (("empty_id", 1), ("multiple_ids", 1), ("duplicate_id", 3)):
            _scenario(case, mode)
            _error(_invoke(case), "scope_ids")
            calls = _calls(case)
            _require(
                len(calls) == count and all(row["args"][4] == "ps" for row in calls),
                "C75 incomplete or ambiguous IDs must never start unscoped stats",
            )
            _missing_report(case)


def test_changed_scope_after_sampling_discards_the_unpublished_report(tmp_path: Path) -> None:
    with _owned(tmp_path) as case:
        _scenario(case, "changed_id")
        _error(_invoke(case), "scope_changed")
        calls = _calls(case)
        _require(
            len(calls) == 7 and sum(row["args"][4] == "stats" for row in calls) == 1,
            "C75 changed scope must stop after its same-round contradictory scope comparison",
        )
        _missing_report(case)


def test_malformed_or_incomplete_stats_are_rejected_without_fabricated_values(
    tmp_path: Path,
) -> None:
    cases = (
        ("unknown_id", "stats_format"),
        ("duplicate_stats", "stats_format"),
        ("missing_stats", "stats_format"),
        ("unknown_unit", "memory_format"),
        ("malformed_memory", "memory_format"),
        ("zero_limit", "memory_limit"),
    )
    with _owned(tmp_path) as case:
        for mode, category in cases:
            _scenario(case, mode)
            _error(_invoke(case), category)
            _require(
                len(_calls(case)) == 4, "C75 invalid stats must stop before follow-up discovery"
            )
            _missing_report(case)


def test_cli_failure_private_stderr_and_oversized_output_never_become_a_report(
    tmp_path: Path,
) -> None:
    cases = (
        ("cli_exit", "cli_exit", 7),
        ("cli_stderr", "cli_stderr", 0),
        ("oversized", "cli_output_limit", -1),
    )
    with _owned(tmp_path) as case:
        for mode, category, code in cases:
            _scenario(case, mode)
            _error(_invoke(case), category, code)
            _require(len(_calls(case)) == 4, "C75 failed CLI observation must stop immediately")
            _missing_report(case)


def test_owned_termination_during_a_fixed_command_removes_private_state(tmp_path: Path) -> None:
    with _owned(tmp_path) as case:
        _scenario(case, "wait_signal")
        source = {
            name: hashlib.sha256((case.root / name).read_bytes()).hexdigest()
            for name in ("bin/docker", "scenario.json")
        }
        process = subprocess.Popen(
            [str(SCRIPT), str(case.output)],
            cwd=case.root,
            env=case.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        child_fd: int | None = None
        try:
            ready = case.root / "ready.json"
            deadline = time.monotonic() + 4
            while not ready.exists():
                _require(process.poll() is None, "C75 owned sampler must reach its fixed command")
                _require(time.monotonic() < deadline, "C75 own stub readiness must be bounded")
                time.sleep(0.01)
            info = ready.lstat()
            _require(
                stat.S_ISREG(info.st_mode)
                and not ready.is_symlink()
                and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o600
                and info.st_size <= 128,
                "C75 readiness may come only from this private stub",
            )
            identity = json.loads(ready.read_text(encoding="utf-8"))
            _require(
                set(identity) == {"pid", "ppid"}
                and isinstance(identity["pid"], int)
                and not isinstance(identity["pid"], bool)
                and identity["pid"] > 0
                and identity["ppid"] == process.pid,
                "C75 signal target and child must belong to this created process",
            )
            child_fd = os.pidfd_open(identity["pid"])
            exited, _write, _read = select.select([child_fd], [], [], 0)
            _require(
                process.poll() is None and not exited,
                "C75 signal must address its own living sampler while its fixed command is active",
            )
            process.send_signal(signal.SIGTERM)
            try:
                stdout, stderr = process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                raise AssertionError("C75 owned termination must finish within its bound") from None
            _require(
                process.returncode == 143, "C75 termination must preserve its actual signal code"
            )
            _require(
                stdout == b""
                and stderr == b"DF_MEASURE_ERROR category=terminated cli_rc=-1\n",
                "C75 termination must not publish raw output or a success announcement",
            )
            finished, _write, _error = select.select([child_fd], [], [], 2)
            _require(finished == [child_fd], "C75 own fixed command must exit with its sampler")
            calls = _calls(case)
            _require(
                len(calls) == 4 and sum(row["args"][4] == "stats" for row in calls) == 1,
                "C75 interrupted journey must contain only its three scoped IDs and one stats call",
            )
            _missing_report(case)
            _require(
                not case.socket.exists()
                and not case.socket.is_symlink()
                and not any((case.root / "tmp").iterdir())
                and all(
                    hashlib.sha256((case.root / name).read_bytes()).hexdigest() == digest
                    for name, digest in source.items()
                ),
                "C75 interrupted command must leave no socket or changed fixture inputs",
            )
        finally:
            try:
                if process.poll() is None:
                    process.terminate()
                try:
                    process.communicate(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate(timeout=5)
                    raise AssertionError("C75 owned sampler needed forced cleanup") from None
            finally:
                if child_fd is not None:
                    try:
                        # Observe only the bounded fixed child; never signal a PID from a file.
                        exited, _write, _read = select.select([child_fd], [], [], 12)
                        _require(exited == [child_fd], "C75 own fixed command must end")
                    finally:
                        os.close(child_fd)
