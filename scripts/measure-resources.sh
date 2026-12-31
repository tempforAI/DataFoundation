#!/bin/sh
# Standard tier 2 memory sampler. Never selects an implicit Docker target.
umask 077
exec python3 -I -B - "$@" <<'PY'
from __future__ import annotations

import os
import re
import secrets
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import time
from decimal import Decimal, localcontext
from pathlib import Path

SERVICES = ("df-server", "df-postgres", "df-worker")
MAX_SAMPLES = 3600
COMMAND_SECONDS = 5
OUTPUT_LIMIT = 8192
NANOSECONDS = Decimal(1_000_000_000)
MIB = Decimal(1_048_576)
UNITS = {
    "B": 1, "kB": 1000, "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4,
    "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4,
}
SIZE = re.compile(r"([0-9]{1,19}(?:\.[0-9]{1,9})?)\s*(B|kB|KB|MB|GB|TB|KiB|MiB|GiB|TiB)")
ID = re.compile(r"[0-9a-f]{64}")


class MeasureError(Exception):
    def __init__(self, category: str, cli_rc: int | None = None):
        self.category = category
        self.cli_rc = cli_rc


class Terminated(Exception):
    pass


termination_signal: int | None = None
publication_sealed = False


def stop(signum: int, _frame: object) -> None:
    global termination_signal
    if termination_signal is None and not publication_sealed:
        termination_signal = signum


def check_stop() -> None:
    if termination_signal == signal.SIGINT:
        raise KeyboardInterrupt()
    if termination_signal is not None:
        raise Terminated()


def seal_publication() -> None:
    global publication_sealed
    # Earlier stop requests still roll back; later ones leave this durable report complete.
    publication_sealed = True
    check_stop()


def fail(category: str, cli_rc: int | None = None) -> None:
    raise MeasureError(category, cli_rc)


def decimal_text(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def seconds(nanoseconds: int) -> str:
    with localcontext() as context:
        context.prec = 80
        return decimal_text(Decimal(nanoseconds) / NANOSECONDS)


def mib(value: Decimal) -> str:
    with localcontext() as context:
        context.prec = 80
        return decimal_text(value / MIB)


def identity(info: os.stat_result) -> tuple[int, int, int]:
    return info.st_dev, info.st_ino, info.st_uid


def open_parent(path: Path) -> int:
    if not path.is_absolute() or path == Path("/") or any(
        part in (".", "..") or any(ord(char) < 32 or ord(char) == 127 for char in part)
        for part in path.parts[1:]
    ):
        fail("output_path")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open("/", flags)
    try:
        for component in path.parts[1:]:
            following = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = following
        info = os.fstat(descriptor)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            fail("output_parent")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def absent(parent: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return True
    return False


def check_parent(path: Path, descriptor: int, expected: tuple[int, int, int]) -> None:
    check = open_parent(path)
    try:
        if identity(os.fstat(check)) != expected or identity(os.fstat(descriptor)) != expected:
            fail("output_changed")
    finally:
        os.close(check)


def memory(raw: str) -> tuple[Decimal, Decimal]:
    parts = raw.split(" / ")
    if len(parts) != 2:
        fail("memory_format")
    values = []
    with localcontext() as context:
        context.prec = 80
        for part in parts:
            match = SIZE.fullmatch(part)
            if match is None:
                fail("memory_format")
            values.append(Decimal(match[1]) * UNITS[match[2]])
    if values[1] <= 0:
        fail("memory_limit")
    return values[0], values[1]


def terminate(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=1)


def command(arguments: list[str], environment: dict[str, str], cwd: Path) -> bytes:
    check_stop()
    process = subprocess.Popen(
        arguments,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=environment,
        cwd=cwd,
        start_new_session=True,
    )
    output = {0: bytearray(), 1: bytearray()}
    deadline = time.monotonic() + COMMAND_SECONDS
    try:
        check_stop()
        assert process.stdout is not None and process.stderr is not None
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ, 0)
            selector.register(process.stderr, selectors.EVENT_READ, 1)
            while selector.get_map():
                check_stop()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    fail("cli_timeout")
                events = selector.select(remaining)
                check_stop()
                for key, _events in events:
                    data = os.read(key.fileobj.fileno(), 4096)
                    if not data:
                        selector.unregister(key.fileobj)
                        continue
                    value = output[key.data]
                    value.extend(data)
                    if len(value) > OUTPUT_LIMIT:
                        fail("cli_output_limit")
            check_stop()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                fail("cli_timeout")
            try:
                result = process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                check_stop()
                fail("cli_timeout")
            check_stop()
        if result != 0:
            fail("cli_exit", result)
        if output[1]:
            fail("cli_stderr", result)
        return bytes(output[0])
    finally:
        terminate(process)
        if process.stdout is not None:
            process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()


def discover(
    prefix: list[str], environment: dict[str, str], cwd: Path, project: str
) -> tuple[str, str, str]:
    found = []
    for service in SERVICES:
        response = command(
            prefix + [
                "ps", "--no-trunc",
                "--filter", "label=com.docker.compose.project=" + project,
                "--filter", "label=com.docker.compose.service=" + service,
                "--format", "{{.ID}}",
            ],
            environment,
            cwd,
        )
        try:
            text = response.decode("ascii")
        except UnicodeDecodeError:
            fail("scope_ids")
        rows = text.splitlines()
        if len(rows) != 1 or ID.fullmatch(rows[0]) is None:
            fail("scope_ids")
        found.append(rows[0])
    if len(set(found)) != 3:
        fail("scope_ids")
    return found[0], found[1], found[2]


def sample(
    prefix: list[str], environment: dict[str, str], cwd: Path, expected: tuple[str, str, str]
) -> tuple[tuple[Decimal, Decimal], ...]:
    response = command(
        prefix + [
            "stats", "--no-stream", "--no-trunc", "--format", "{{.ID}}\t{{.MemUsage}}",
            *expected,
        ],
        environment,
        cwd,
    )
    try:
        rows = response.decode("ascii").splitlines()
    except UnicodeDecodeError:
        fail("stats_format")
    values = {}
    for row in rows:
        fields = row.split("\t")
        if len(fields) != 2 or fields[0] not in expected or fields[0] in values:
            fail("stats_format")
        values[fields[0]] = memory(fields[1])
    if len(rows) != 3 or set(values) != set(expected):
        fail("stats_format")
    return tuple(values[item] for item in expected)


def report(records: list[tuple[int, int, int, int, tuple[tuple[Decimal, Decimal], ...]]]) -> str:
    lines = [
        "# Standard tier 2 resident service memory samples",
        "",
        "Scope: df-server, df-postgres, df-worker only.",
        "Excluded: df-init, df-tools, df-caddy, test services and other projects.",
        "Values are Docker displayed usage and limits, not RSS, configured quotas or OOM proof.",
        "The one-second start interval is a target; actual monotonic times and delays follow.",
        "This report does not establish target-machine performance or R-01 acceptance.",
        "",
        "| Sample | Start (s) | End (s) | Interval (s) | Schedule delay (s) | "
        "df-server used (MiB) | df-server shown limit (MiB) | "
        "df-postgres used (MiB) | df-postgres shown limit (MiB) | "
        "df-worker used (MiB) | df-worker shown limit (MiB) | Same-round total (MiB) |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    origin = records[0][0]
    peaks = [Decimal(0), Decimal(0), Decimal(0)]
    simultaneous_peak = Decimal(0)
    for number, (start, end, interval, delay, values) in enumerate(records, 1):
        used = [value[0] for value in values]
        with localcontext() as context:
            context.prec = 80
            total = sum(used, Decimal(0))
        peaks = [max(previous, value) for previous, value in zip(peaks, used, strict=True)]
        simultaneous_peak = max(simultaneous_peak, total)
        cells = [str(number), seconds(start - origin), seconds(end - origin),
                 seconds(interval), seconds(delay)]
        for usage, limit in values:
            cells.extend((mib(usage), mib(limit)))
        cells.append(mib(total))
        lines.append("| " + " | ".join(cells) + " |")
    lines.extend(("", "| Service | Peak used (MiB) |", "| --- | --- |"))
    lines.extend("| " + service + " | " + mib(value) + " |"
                 for service, value in zip(SERVICES, peaks, strict=True))
    lines.extend(("", "| Metric | MiB |", "| --- | --- |",
                  "| Maximum same-round total | " + mib(simultaneous_peak) + " |", ""))
    return "\n".join(lines)


def main() -> int:
    check_stop()
    if len(sys.argv) != 2:
        fail("arguments")
    raw_output = sys.argv[1]
    if not raw_output.startswith("/") or "//" in raw_output or any(
        part in ("", ".", "..") for part in raw_output[1:].split("/")
    ):
        fail("output_path")
    output = Path(raw_output)
    if not output.name.endswith(".md") or len(os.fsencode(output.name)) > 255 or any(
        ord(char) < 32 or ord(char) == 127 for char in output.name
    ):
        fail("output_path")
    project = os.environ.get("DF_MEASURE_PROJECT", "")
    socket = os.environ.get("DF_MEASURE_SOCKET", "")
    count = os.environ.get("DF_MEASURE_SAMPLES", "")
    if re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", project) is None:
        fail("project")
    if re.fullmatch(r"/[A-Za-z0-9_.\-/]+", socket) is None or any(
        part in ("", ".", "..") for part in socket[1:].split("/")
    ) or not 1 <= len(os.fsencode(socket)) <= 107:
        fail("socket_path")
    if re.fullmatch(r"[1-9][0-9]{0,3}", count) is None or not 1 <= int(count) <= MAX_SAMPLES:
        fail("sample_count")
    count_value = int(count)
    path = os.environ.get("PATH", "")
    if not path or len(path) > 8192 or any(
        not part.startswith("/") or any(ord(char) < 32 or ord(char) == 127 for char in part)
        for part in path.split(os.pathsep)
    ):
        fail("executable_path")
    docker = shutil.which("docker", path=path)
    if docker is None:
        fail("docker_missing")
    docker = str(Path(docker).resolve(strict=True))
    executable = os.stat(docker, follow_symlinks=False)
    if not stat.S_ISREG(executable.st_mode) or stat.S_IMODE(executable.st_mode) & 0o022:
        fail("executable_path")
    if not shutil.rmtree.avoids_symlink_attacks:
        fail("cleanup_unavailable")
    parent_path = output.parent
    parent = open_parent(parent_path)
    private_name = ".df-measure-" + secrets.token_hex(16)
    private_identity = None
    temporary_name = ".df-measure-report-" + secrets.token_hex(16)
    report_identity = None
    published = False
    completed = False
    try:
        parent_identity = identity(os.fstat(parent))
        if not absent(parent, output.name):
            fail("output_exists")
        check_stop()
        os.mkdir(private_name, 0o700, dir_fd=parent)
        private = parent_path / private_name
        private_info = os.stat(private_name, dir_fd=parent, follow_symlinks=False)
        private_identity = identity(private_info)
        if private_info.st_uid != os.geteuid() or not stat.S_ISDIR(private_info.st_mode) or (
            stat.S_IMODE(private_info.st_mode) != 0o700
        ):
            fail("private_root")
        for child in ("home", "tmp", "docker-config"):
            os.mkdir(private / child, 0o700)
        environment = {
            "PATH": path, "HOME": str(private / "home"), "TMPDIR": str(private / "tmp"),
            "LC_ALL": "C", "LANG": "C",
        }
        prefix = [docker, "--host", "unix://" + socket, "--config", str(private / "docker-config")]
        records = []
        expected = None
        previous_start = None
        for _index in range(count_value):
            check_stop()
            target = time.monotonic_ns() if previous_start is None else previous_start + 1_000_000_000
            while (remaining := target - time.monotonic_ns()) > 0:
                check_stop()
                time.sleep(remaining / 1_000_000_000)
            check_stop()
            start = time.monotonic_ns()
            check_parent(parent_path, parent, parent_identity)
            current = discover(prefix, environment, private, project)
            if expected is None:
                expected = current
            elif current != expected:
                fail("scope_changed")
            values = sample(prefix, environment, private, expected)
            if discover(prefix, environment, private, project) != expected:
                fail("scope_changed")
            end = time.monotonic_ns()
            if end < start:
                fail("clock")
            interval = 0 if previous_start is None else start - previous_start
            records.append((start, end, interval, max(0, start - target), values))
            previous_start = start
        check_stop()
        content = report(records).encode("utf-8")
        descriptor = os.open(
            temporary_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600, dir_fd=parent,
        )
        try:
            report_identity = identity(os.fstat(descriptor))
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb", closefd=False) as stream:
                stream.write(content)
                stream.flush()
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        check_stop()
        check_parent(parent_path, parent, parent_identity)
        current_root = os.stat(private_name, dir_fd=parent, follow_symlinks=False)
        if identity(current_root) != private_identity or not stat.S_ISDIR(current_root.st_mode):
            fail("private_changed")
        shutil.rmtree(private_name, dir_fd=parent)
        private_identity = None
        temporary_info = os.stat(temporary_name, dir_fd=parent, follow_symlinks=False)
        if identity(temporary_info) != report_identity or not stat.S_ISREG(temporary_info.st_mode):
            fail("report_changed")
        check_stop()
        os.link(temporary_name, output.name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
        published = True
        check_stop()
        os.unlink(temporary_name, dir_fd=parent)
        temporary_name = ""
        os.fsync(parent)
        seal_publication()
        completed = True
    finally:
        try:
            if private_identity is not None:
                current_root = os.stat(private_name, dir_fd=parent, follow_symlinks=False)
                if identity(current_root) != private_identity or not stat.S_ISDIR(current_root.st_mode):
                    fail("private_changed")
                shutil.rmtree(private_name, dir_fd=parent)
            if temporary_name and report_identity is not None:
                current_report = os.stat(temporary_name, dir_fd=parent, follow_symlinks=False)
                if identity(current_report) != report_identity or not stat.S_ISREG(current_report.st_mode):
                    fail("report_changed")
                os.unlink(temporary_name, dir_fd=parent)
            if published and not completed:
                current_output = os.stat(output.name, dir_fd=parent, follow_symlinks=False)
                if identity(current_output) == report_identity and stat.S_ISREG(current_output.st_mode):
                    os.unlink(output.name, dir_fd=parent)
        finally:
            os.close(parent)
    print("DF_MEASURE_SUCCESS samples=" + str(count_value) + " services=3")
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    try:
        raise SystemExit(main())
    except MeasureError as error:
        cli_rc = -1 if error.cli_rc is None else error.cli_rc
        print("DF_MEASURE_ERROR category=" + error.category + " cli_rc=" + str(cli_rc), file=sys.stderr)
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        print("DF_MEASURE_ERROR category=interrupted cli_rc=-1", file=sys.stderr)
        raise SystemExit(130) from None
    except Terminated:
        print("DF_MEASURE_ERROR category=terminated cli_rc=-1", file=sys.stderr)
        raise SystemExit(143) from None
    except Exception:
        print("DF_MEASURE_ERROR category=io cli_rc=-1", file=sys.stderr)
        raise SystemExit(1) from None
PY
