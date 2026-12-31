"""Render three first-install profiles without a Docker daemon or started services.

This is a configuration-limit check for 14-06, not a deployment or RSS measurement.
The original initializer creates secrets only in this test's private temporary tree;
no generated configuration or command output is included in the public report.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from datafoundation.config import Role, load_settings

ROOT = Path(__file__).resolve().parents[3]
MIB = 1024 * 1024
SOURCE_PATHS = (
    "scripts/init-env.sh",
    "scripts/init_env.py",
    "scripts/env-example.template",
    "deploy/.env.example",
    "deploy/docker-compose.yml",
    "deploy/docker-compose.https.yml",
    "deploy/Caddyfile",
    "deploy/pg-init/01-app-role.sh",
)
WORKER_KEYS = ("DF_WORKER_MEM_LIMIT", "DF_WORKER_CPUS", "DF_WORKER_CONCURRENCY")
SERVICE_PROFILES = {
    "df-init": (),
    "df-postgres": ("pg",),
    "df-server": (),
    "df-worker": ("worker",),
    "df-tools": ("tools",),
    "df-caddy": (),
}


def _require(condition: bool, code: str) -> None:
    # Fixed diagnostics prevent subprocess arguments, configuration and secrets
    # from entering assertion representations or exception messages.
    if not condition:
        raise AssertionError(code)


def _fingerprints() -> dict[str, str]:
    result = {}
    for name in SOURCE_PATHS:
        path = ROOT / name
        _require(path.is_file() and not path.is_symlink(), "C61 original input must be regular")
        _require(path.resolve().is_relative_to(ROOT), "C61 original input must remain in checkout")
        result[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def _copy_sources(work: Path) -> None:
    for name in SOURCE_PATHS:
        source = ROOT / name
        target = work / name
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        data = source.read_bytes()
        target.write_bytes(data)
        target.chmod(stat.S_IMODE(source.stat().st_mode))
        _require(target.read_bytes() == data, "C61 temporary input must match original bytes")


def _environment(work: Path, socket: Path) -> tuple[dict[str, str], str]:
    python = Path(sys.executable).resolve().parent
    _require((python / "python3").is_file(), "C61 original Python executable must be available")
    docker = shutil.which("docker", path="/usr/local/bin:/usr/bin:/bin")
    if docker is None:
        raise AssertionError("C61 original Docker CLI must be available")
    for name in ("home", "tmp", "docker-config", "private"):
        (work / name).mkdir(mode=0o700)
    _require(not socket.exists() and not socket.is_symlink(), "C61 Docker socket must not exist")
    env = {
        "PATH": os.pathsep.join((str(python), "/usr/local/bin", "/usr/bin", "/bin")),
        "HOME": str(work / "home"),
        "TMPDIR": str(work / "tmp"),
        "XDG_CONFIG_HOME": str(work / "home" / "config"),
        "XDG_CACHE_HOME": str(work / "home" / "cache"),
        "DOCKER_CONFIG": str(work / "docker-config"),
        "DOCKER_HOST": "unix://" + str(socket),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        "NO_COLOR": "1",
        "COMPOSE_ANSI": "never",
    }
    _require(
        not any(key.startswith("DF_") or key == "COMPOSE_PROFILES" for key in env),
        "C61 initializer must not inherit deployment overrides",
    )
    return env, docker


def _run(argv: list[str], work: Path, env: dict[str, str], label: str) -> tuple[Path, Path]:
    _require(label in ("generate", "default", "tools", "https"), "C61 command identity is fixed")
    out_path = work / "private" / (label + ".stdout")
    err_path = work / "private" / (label + ".stderr")
    with out_path.open("xb") as stdout, err_path.open("xb") as stderr:
        out_path.chmod(0o600)
        err_path.chmod(0o600)
        try:
            result = subprocess.run(
                argv,
                cwd=work,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                timeout=45,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise AssertionError("C61 original command did not complete") from None
    if result.returncode != 0:
        print(f"C61_COMMAND_RC {label} {result.returncode}")
    _require(result.returncode == 0, "C61 original command must return zero")
    for path in (out_path, err_path):
        _require(
            path.is_file() and stat.S_IMODE(path.stat().st_mode) == 0o600,
            "C61 raw command output must remain private",
        )
    return out_path, err_path


# These are the original four public success lines for the fixed HTTPS CLI inputs.
_CLI_NEXT_COMMAND = "docker compose -f deploy/docker-compose.yml up -d --wait。"
_CLI_LINES = (
    "配置已生成（权限 600）；生成的密钥与口令不会显示。",
    "请离线保存 DF_MASTER_KEY、DF_BACKUP_KEY，与备份分开。",
    f"下一步：构建/加载已验证镜像，再运行 {_CLI_NEXT_COMMAND}",
    "主程序侧按《14》§4 生成配对码与允许的范围；配对成功后删除配对码。",
    "",
)
_CLI_DIGEST = hashlib.sha256("\n".join(_CLI_LINES).encode()).digest()


def _file_digest(path: Path) -> bytes:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def _generated_values(path: Path) -> dict[str, str]:
    _require(
        path.is_file() and not path.is_symlink() and stat.S_IMODE(path.stat().st_mode) == 0o600,
        "C61 generated configuration must be a private regular file",
    )
    wanted = (
        *WORKER_KEYS,
        "DF_TIER",
        "COMPOSE_PROFILES",
        "DF_JOBS_EMBEDDED",
        "DF_WORKER_TASK_MEMORY",
    )
    values: dict[str, str] = {}
    try:
        with path.open(encoding="utf-8") as source:
            for line in source:
                for key in wanted:
                    prefix = key + "="
                    if line.startswith(prefix):
                        _require(key not in values, "C61 generated resource keys must be unique")
                        values[key] = line[len(prefix) :].removesuffix("\n")
                        break
    except (OSError, UnicodeError):
        raise AssertionError("C61 generated configuration must be readable privately") from None
    return values


def _render(
    docker: str,
    work: Path,
    env: dict[str, str],
    env_file: Path,
    label: str,
) -> dict[str, dict[str, Any]]:
    command = [
        docker,
        "compose",
        "--ansi",
        "never",
        "--project-directory",
        str(work / "deploy"),
        "--env-file",
        str(env_file),
        "-f",
        str(work / "deploy/docker-compose.yml"),
    ]
    current_env = dict(env)
    if label == "tools":
        command.extend(("--profile", "tools"))
    elif label == "https":
        command.extend(("-f", str(work / "deploy/docker-compose.https.yml")))
        current_env["DF_DOMAIN"] = "c61.invalid"
    else:
        _require(label == "default", "C61 only the original three render modes are permitted")
    command.extend(("config", "--format", "json"))
    stdout, _ = _run(command, work, current_env, label)
    try:
        model = json.loads(stdout.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        raise AssertionError("C61 original Compose must return a JSON model") from None
    if not isinstance(model, dict) or not isinstance(model.get("services"), dict):
        raise AssertionError("C61 original Compose must return a service model")
    result = {}
    for name, service in model["services"].items():
        if (
            not isinstance(name, str)
            or name not in SERVICE_PROFILES
            or not isinstance(service, dict)
        ):
            raise AssertionError("C61 rendered model contains an unexpected service")
        profiles = service.get("profiles", [])
        _require(
            isinstance(profiles, list) and tuple(profiles) == SERVICE_PROFILES[name],
            "C61 rendered service profiles must match the original definitions",
        )
        result[name] = service
    return result


def _mib(service: dict[str, Any]) -> int:
    value = service.get("mem_limit")
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]*", value):
        value = int(value)
    _require(
        isinstance(value, int) and not isinstance(value, bool) and value > 0,
        "C61 rendered memory must be a positive byte count",
    )
    if not isinstance(value, int):
        raise AssertionError("C61 rendered memory must be integral")
    _require(value % MIB == 0, "C61 rendered memory must have exact MiB units")
    return value // MIB


def _cpu(service: dict[str, Any]) -> float:
    value = service.get("cpus")
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        raise AssertionError("C61 rendered CPU must be numeric")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        raise AssertionError("C61 rendered CPU must be numeric") from None
    _require(0 < result < float("inf"), "C61 rendered CPU must be finite and positive")
    return result


def _worker_values(service: dict[str, Any]) -> tuple[int, int]:
    original = service.get("environment")
    if not isinstance(original, dict):
        raise AssertionError("C61 rendered worker must have an environment mapping")
    nonnull: dict[str, str] = {}
    for key, value in original.items():
        if not isinstance(key, str):
            raise AssertionError("C61 rendered worker keys must be strings")
        if value is not None:
            if not isinstance(value, str):
                raise AssertionError("C61 rendered worker values must be strings or null")
            nonnull[key] = value
    try:
        settings = load_settings(nonnull, Role.WORKER)
    except Exception:
        raise AssertionError("C61 original worker settings must accept rendered values") from None
    concurrency = settings.worker_concurrency
    task_mib = settings.worker_task_memory
    _require(
        isinstance(concurrency, int) and not isinstance(concurrency, bool),
        "C61 original settings must produce an integral concurrency",
    )
    _require(
        isinstance(task_mib, int) and not isinstance(task_mib, bool),
        "C61 original settings must produce integral task memory",
    )
    return int(concurrency), int(task_mib)


def _check_profile(tmp_path: Path, case: str, tier: str, no_worker: bool, socket: Path) -> None:
    before = _fingerprints()
    work = tmp_path.resolve() / "c61-owned"
    _require(not work.is_relative_to(ROOT), "C61 temporary deployment must be outside checkout")
    _require(not work.exists() and not work.is_symlink(), "C61 temporary deployment must be new")
    work.mkdir(mode=0o700)
    try:
        _copy_sources(work)
        env, docker = _environment(work, socket)
        env_file = work / "deploy/.env"
        args = [
            "/bin/sh",
            str(work / "scripts/init-env.sh"),
            "--non-interactive",
            "--mode",
            "single",
            "--tier",
            tier,
            "--public-url",
            "https://c61-data.invalid",
            "--zens-url",
            "https://c61-main.invalid",
            "--output",
            str(env_file),
        ]
        if no_worker:
            args.append("--no-worker")
        stdout, stderr = _run(args, work, env, "generate")
        generated = _file_digest(env_file)
        values = _generated_values(env_file)
        _require(values.get("DF_TIER") == tier, "C61 generated tier must be the requested tier")
        profiles = values.get("COMPOSE_PROFILES", "")
        _require(
            profiles == ("pg" if no_worker else "pg,worker"),
            "C61 generated profiles must reflect the original CLI selection",
        )
        _require(
            values.get("DF_JOBS_EMBEDDED") == ("true" if no_worker else "false"),
            "C61 generated embedded mode must reflect the original CLI selection",
        )
        _require(
            _file_digest(stdout) == _CLI_DIGEST and stderr.stat().st_size == 0,
            "C61 initializer output must contain exactly the original public success text",
        )
        base = _render(docker, work, env, env_file, "default")
        selected = set(profiles.split(","))
        active = sorted(
            name
            for name, service in base.items()
            if not service.get("profiles") or selected.intersection(service["profiles"])
        )
        required = {"df-init", "df-postgres", "df-server"}
        if not no_worker:
            required.add("df-worker")
        _require(set(active) == required, "C61 original selected service set must be exact")
        _require(base["df-init"].get("restart") == "no", "C61 init must remain one-shot")
        resident = sorted(name for name in active if name != "df-init")
        _require(
            all(base[name].get("restart") == "unless-stopped" for name in resident),
            "C61 resident services must retain the original restart policy",
        )
        service_mib = {name: _mib(base[name]) for name in active}
        service_cpu = {name: _cpu(base[name]) for name in active}
        concurrency: int | None = None
        task_mib: int | None = None
        if not no_worker:
            concurrency, task_mib = _worker_values(base["df-worker"])
        tools = _render(docker, work, env, env_file, "tools")
        _require("df-tools" in tools, "C61 original on-demand tools must be rendered")
        _require(tools["df-tools"].get("restart") == "no", "C61 tools must remain on-demand")
        secure = _render(docker, work, env, env_file, "https")
        _require("df-caddy" in secure, "C61 original optional HTTPS service must be rendered")
        _require(
            all(
                name in secure
                and _mib(secure[name]) == service_mib[name]
                and _cpu(secure[name]) == service_cpu[name]
                for name in active
            ),
            "C61 optional HTTPS must not change the default services' resource limits",
        )
        _require(
            _file_digest(env_file) == generated, "C61 rendering must not change generated config"
        )
        _require(
            not socket.exists() and not socket.is_symlink(), "C61 Docker must stay disconnected"
        )
        _require(_fingerprints() == before, "C61 original checkout inputs must remain unchanged")
        report = {
            "case": case,
            "active": active,
            "service_mib": service_mib,
            "service_cpu": service_cpu,
            "steady_mib": sum(service_mib[name] for name in resident),
            "worker_concurrency": concurrency,
            "task_mib": task_mib,
            "init_mib": service_mib["df-init"],
            "init_cpu": service_cpu["df-init"],
            "tools_mib": _mib(tools["df-tools"]),
            "tools_cpu": _cpu(tools["df-tools"]),
            "caddy_mib": _mib(secure["df-caddy"]),
            "caddy_cpu": _cpu(secure["df-caddy"]),
        }
        # Report only actual, already-validated safe observations, before any
        # expected resource comparison. The same expectations apply to both product stages.
        print("C61_PROFILE " + json.dumps(report, sort_keys=True, allow_nan=False))
        expected_total = {"tier1-no-worker": 1536, "tier1-upload": 2560, "tier2": 3072}[case]
        assert report["steady_mib"] == expected_total
        assert service_mib["df-server"] == 1024 and service_cpu["df-server"] == 2
        assert service_mib["df-postgres"] == 512 and service_cpu["df-postgres"] == 1
        assert (report["init_mib"], report["init_cpu"]) == (128, 0.5)
        assert (report["tools_mib"], report["tools_cpu"]) == (1024, 1)
        assert (report["caddy_mib"], report["caddy_cpu"]) == (128, 0.5)
        assert "DF_WORKER_TASK_MEMORY" not in values
        if no_worker:
            assert report["worker_concurrency"] is None and report["task_mib"] is None
            assert all(key not in values for key in WORKER_KEYS)
        else:
            assert task_mib == 512
            observed_worker = (service_mib["df-worker"], service_cpu["df-worker"], concurrency)
            if tier == "1":
                assert observed_worker == (1024, 1, 1)
                assert tuple(values.get(key) for key in WORKER_KEYS) == ("1g", "1.0", "1")
            else:
                assert observed_worker == (1536, 2, 2)
                assert all(key not in values for key in WORKER_KEYS)
    finally:
        _require(work == tmp_path.resolve() / "c61-owned", "C61 cleanup ownership must be exact")
        _require(not work.is_symlink(), "C61 cleanup root must remain a directory")
        try:
            shutil.rmtree(work)
        except OSError:
            raise AssertionError("C61 owned configuration could not be removed") from None
        _require(not work.exists(), "C61 owned configuration and private outputs must be removed")
        _require(_fingerprints() == before, "C61 checkout must remain unchanged after cleanup")


def _with_short_socket(tmp_path: Path, case: str, tier: str, no_worker: bool) -> None:
    # The job sets TMPDIR beside this exact pytest basetemp, outside the checkout.
    parent = Path(os.environ["TMPDIR"])
    _require(
        parent.is_absolute()
        and parent.resolve(strict=True) == parent
        and parent == tmp_path.resolve(strict=True).parent.parent / "tmp"
        and not parent.is_relative_to(ROOT)
        and not ROOT.is_relative_to(parent)
        and stat.S_IMODE(parent.stat().st_mode) == 0o700,
        "C61 socket parent must be the existing private job temporary directory",
    )
    short = tempfile.TemporaryDirectory(prefix="s-", dir=parent)
    directory = Path(short.name)
    socket = directory / "s"
    try:
        _require(
            directory.parent == parent
            and directory.resolve(strict=True) == directory
            and stat.S_IMODE(directory.stat().st_mode) == 0o700,
            "C61 socket directory must be a new private child",
        )
        size = len(os.fsencode(socket))
        _require(0 < size < 108, "C61 absent Unix socket must fit the Linux transport")
        _require(not socket.exists() and not socket.is_symlink(), "C61 socket must be absent")
        _require(case in ("tier1-no-worker", "tier1-upload", "tier2"), "C61 case must be known")
        print(f"C61_SOCKET_BYTES {case} {size}")
        _check_profile(tmp_path, case, tier, no_worker, socket)
    finally:
        absent = not socket.exists() and not socket.is_symlink()
        _require(
            directory.parent == parent and not directory.is_symlink(),
            "C61 socket cleanup must stay in its private child",
        )
        short.cleanup()
        _require(
            not directory.exists() and not directory.is_symlink(),
            "C61 private socket directory must be removed",
        )
        _require(absent, "C61 Docker socket must remain absent through cleanup")


def _exercise(tmp_path: Path, case: str, tier: str, no_worker: bool) -> None:
    try:
        _with_short_socket(tmp_path, case, tier, no_worker)
    except Exception as error:
        known = (
            (AssertionError, "assertion"),
            (TypeError, "type"),
            (ValueError, "value"),
            (KeyError, "key"),
            (OSError, "os"),
        )
        category = next((label for cls, label in known if isinstance(error, cls)), "other")
        lines: list[int] = []
        trace = error.__traceback__
        while trace is not None and len(lines) < 16:
            if trace.tb_frame.f_code.co_filename == _exercise.__code__.co_filename:
                lines.append(trace.tb_lineno)
            trace = trace.tb_next
        if case in ("tier1-no-worker", "tier1-upload", "tier2"):
            diagnostic = {"case": case, "category": category, "lines": lines}
            print("C61_CASE_DIAG " + json.dumps(diagnostic, sort_keys=True))
        raise


@pytest.mark.req("14:14-06")
def test_tier1_without_worker_resources(tmp_path: Path) -> None:
    _exercise(tmp_path, "tier1-no-worker", "1", True)


@pytest.mark.req("14:14-06")
def test_tier1_upload_worker_resources(tmp_path: Path) -> None:
    _exercise(tmp_path, "tier1-upload", "1", False)


@pytest.mark.req("14:14-06")
def test_tier2_default_worker_resources(tmp_path: Path) -> None:
    _exercise(tmp_path, "tier2", "2", False)
