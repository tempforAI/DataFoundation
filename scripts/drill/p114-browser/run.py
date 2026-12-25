#!/usr/bin/env python3
"""Explicit Linux loopback-only synthetic P114 component launcher (manual, not pytest)."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import http.client
import json
import os
import secrets
import signal
import socket
import stat
import subprocess
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def executable(raw: str) -> Path:
    # Retain virtualenv executable symlink path: realpath would lose venv semantics.
    path = Path(raw).absolute()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError("explicit executable not available")
    return path


def directory(raw: str) -> Path:
    path = Path(raw).resolve(strict=True)
    if not path.is_dir():
        raise ValueError("explicit directory not available")
    return path


def options() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--synthetic-confirm", action="store_true", required=True)
    parser.add_argument("--df-server", type=directory, required=True)
    parser.add_argument("--df-python", type=executable, required=True)
    parser.add_argument("--df-dist", type=directory, required=True)
    parser.add_argument("--zens-bin", type=executable, required=True)
    parser.add_argument("--zens-packs", type=directory, required=True)
    parser.add_argument("--zens-dist", type=directory, required=True)
    parser.add_argument("--agent-source", type=directory, required=True)
    parser.add_argument("--agent-python", type=executable, required=True)
    parser.add_argument("--pg-bin", type=directory, required=True)
    parser.add_argument("--extensions", type=directory, required=True)
    parser.add_argument("--node", type=executable, required=True)
    parser.add_argument("--playwright", type=directory, required=True)
    parser.add_argument("--chromium", type=executable, required=True)
    parser.add_argument("--output-parent", type=directory, required=True)
    parser.add_argument("--base-port", type=int, required=True)
    args = parser.parse_args()
    if not 1024 <= args.base_port <= 65531:
        parser.error("base-port must identify five adjacent unprivileged ports")
    if os.geteuid() == 0:
        parser.error("run as an unprivileged user (initdb cannot run as root)")
    for path in (
        args.df_server / "datafoundation",
        args.df_server / "migrations",
        args.df_server / "tests/support",
        args.agent_source / "zens_agent",
    ):
        if not path.is_dir():
            parser.error("required frozen source is missing")
    for path in (
        args.df_dist / "index.html",
        args.zens_dist / "index.html",
        args.playwright / "package.json",
        args.extensions / "duckdb-extensions.lock",
    ):
        if not path.is_file():
            parser.error("required built artifact or reviewed lock is missing")
    for name in ("initdb", "pg_ctl", "createdb"):
        executable(str(args.pg_bin / name))
    return args


@contextlib.contextmanager
def reserve_ports(base: int):
    """Cooperative unique locks per port plus actual bind probe, no stale PID killing."""
    # Use the actual temporary root and retain its directory descriptor.
    # A world-writable root is acceptable only if it is root-owned and sticky.
    temp_root = Path(tempfile.gettempdir())
    if not temp_root.is_absolute() or temp_root.resolve(strict=True) != temp_root:
        raise RuntimeError("unsafe system temp root")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with contextlib.ExitStack() as locks:
        root_fd = os.open(temp_root, directory_flags)
        locks.callback(os.close, root_fd)
        root_stat = os.fstat(root_fd)
        if (
            not stat.S_ISDIR(root_stat.st_mode)
            or root_stat.st_uid not in {0, os.getuid()}
            or (
                root_stat.st_mode & 0o022
                and (root_stat.st_uid != 0 or not root_stat.st_mode & stat.S_ISVTX)
            )
        ):
            raise RuntimeError("unsafe system temp root")
        name = f"df-p114-loopback-locks-{os.getuid()}"
        try:
            os.mkdir(name, mode=0o700, dir_fd=root_fd)
        except FileExistsError:
            pass
        lock_dir_fd = os.open(name, directory_flags, dir_fd=root_fd)
        locks.callback(os.close, lock_dir_fd)
        directory_stat = os.fstat(lock_dir_fd)
        if (
            not stat.S_ISDIR(directory_stat.st_mode)
            or directory_stat.st_uid != os.getuid()
            or stat.S_IMODE(directory_stat.st_mode) != 0o700
        ):
            raise RuntimeError("unsafe port lock directory")
        for port in range(base, base + 5):
            fd = os.open(
                str(port),
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                0o600,
                dir_fd=lock_dir_fd,
            )
            locks.callback(os.close, fd)
            st = os.fstat(fd)
            if (
                not stat.S_ISREG(st.st_mode)
                or st.st_uid != os.getuid()
                or stat.S_IMODE(st.st_mode) != 0o600
                or st.st_nlink != 1
            ):
                raise RuntimeError("unsafe port lock file")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with contextlib.ExitStack() as sockets:
            for port in range(base, base + 5):
                sock = sockets.enter_context(socket.socket())
                sock.bind(("127.0.0.1", port))
        # Sockets are released only after all five were proven free;
        # locks protect cooperating invocations until both PG clusters stop.
        yield


def owns_listener(pid: int, port: int) -> bool:
    """Linux: refuse to query another process if an unrelated bind races preflight."""
    try:
        inodes = {
            link.removeprefix("socket:[").removesuffix("]")
            for fd in Path(f"/proc/{pid}/fd").iterdir()
            if (link := os.readlink(fd)).startswith("socket:[")
        }
        for row in Path(f"/proc/{pid}/net/tcp").read_text().splitlines()[1:]:
            fields = row.split()
            if fields[1] == f"0100007F:{port:04X}" and fields[3] == "0A" and fields[9] in inodes:
                return True
    except (OSError, IndexError):
        return False
    return False


def wait_http(proc: subprocess.Popen, port: int, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("synthetic service exited before ready")
        if owns_listener(proc.pid, port):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
            try:
                connection.request("GET", "/healthz")
                if connection.getresponse().status == 200:
                    return
            except OSError:
                pass
            finally:
                connection.close()
        time.sleep(0.2)
    raise RuntimeError("synthetic service did not own a ready listener")


def stop_process(proc: subprocess.Popen) -> None:
    # All spawned service/probe processes have their own process group. A
    # timed-out browser subprocess cannot outlive its test harness silently.
    if proc.poll() is None:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)


def run(args: argparse.Namespace, root: Path) -> None:
    # Never inherit caller application credentials, .env lookup, proxy or PG environment.
    home = root / "home"
    home.mkdir(mode=0o700)
    base_env = {
        "PATH": os.defpath,
        "HOME": str(home),
        "LANG": "en_US.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    gopg, dfpg, gohttp, dfhttp, agenthttp = range(args.base_port, args.base_port + 5)
    pg_names = ("zens-pg", "df-pg")
    passwords = {name: secrets.token_hex(32) for name in pg_names}
    processes: list[subprocess.Popen] = []
    started: list[Path] = []

    def run_pg(cmd: str, *values: str, log: str, env: dict[str, str] | None = None) -> None:
        if cmd not in {"initdb", "pg_ctl", "createdb"}:
            raise RuntimeError("unsupported synthetic PostgreSQL command")
        with (root / log).open("ab") as output:
            subprocess.run(
                [str(args.pg_bin / cmd), *values],
                check=True,
                env=env or base_env,
                cwd=root,
                stdout=output,
                stderr=subprocess.STDOUT,
                timeout=60,
            )

    def start(
        binary: Path, argv: list[str], name: str, env: dict[str, str], cwd: Path = root
    ) -> subprocess.Popen:
        if binary not in {args.agent_python, args.zens_bin, args.df_python}:
            raise RuntimeError("unsupported synthetic service executable")
        with (root / name).open("wb") as output:
            proc = subprocess.Popen(
                [str(binary), *argv],
                env=base_env | env,
                cwd=cwd,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        processes.append(proc)
        return proc

    try:
        for name, port in zip(pg_names, (gopg, dfpg), strict=True):
            cluster = root / name
            # Only a private transient initdb passfile; remove even if init fails.
            pwfile = root / (name + ".password")
            try:
                pwfile.write_text(passwords[name] + "\n")
                pwfile.chmod(0o600)
                run_pg(
                    "initdb",
                    "-D",
                    str(cluster),
                    "-A",
                    "scram-sha-256",
                    "-U",
                    "postgres",
                    "-E",
                    "UTF8",
                    "--locale=en_US.utf8",
                    "--pwfile",
                    str(pwfile),
                    log=name + "-init.log",
                )
            finally:
                pwfile.unlink(missing_ok=True)
            # Record only our fresh cluster before attempted startup.
            started.append(cluster)
            run_pg(
                "pg_ctl",
                "-D",
                str(cluster),
                "-l",
                str(root / (name + ".log")),
                "-o",
                f"-h 127.0.0.1 -p {port} -k ''",
                "-w",
                "start",
                log=name + "-start.log",
            )
        run_pg(
            "createdb",
            "-h",
            "127.0.0.1",
            "-p",
            str(gopg),
            "-U",
            "postgres",
            "zens",
            log="createdb.log",
            env=base_env | {"PGPASSWORD": passwords["zens-pg"]},
        )
        go_origin = f"http://127.0.0.1:{gohttp}"
        df_origin = f"http://127.0.0.1:{dfhttp}"
        agent_origin = f"http://127.0.0.1:{agenthttp}"
        internal = secrets.token_hex(32)
        owner_password = secrets.token_hex(24)
        agent = start(
            args.agent_python,
            ["-m", "zens_agent"],
            "agent.log",
            {
                "PYTHONPATH": str(args.agent_source),
                "ZENS_AGENT_ADDR": f"127.0.0.1:{agenthttp}",
                "ZENS_BACKEND_URL": go_origin,
                "ZENS_INTERNAL_TOKEN": internal,
                "ZENS_LLM_PROVIDER": "fake",
            },
        )
        wait_http(agent, agenthttp)
        go = start(
            args.zens_bin,
            [],
            "zens.log",
            {
                "ZENS_ADMIN_PASSWORD": owner_password,
                "ZENS_PLATFORM_TOKEN": secrets.token_hex(32),
                "ZENS_INTERNAL_TOKEN": internal,
                "ZENS_DATABASE_URL": f"postgresql://postgres:{passwords['zens-pg']}@127.0.0.1:{gopg}/zens",
                "ZENS_MODE": "single",
                "ZENS_SINGLE_TENANT_NAME": "合成机构",
                "ZENS_ADMIN_EMAIL": "synthetic-owner@example.test",
                "ZENS_JWT_SECRET": secrets.token_hex(32),
                "ZENS_SECRET_KEY": secrets.token_hex(32),
                "ZENS_HTTP_ADDR": f"127.0.0.1:{gohttp}",
                "ZENS_PACKS_DIR": str(args.zens_packs),
                "ZENS_STATIC_DIR": str(args.zens_dist),
                "ZENS_AGENT_URL": agent_origin,
            },
        )
        wait_http(go, gohttp)
        probe = start(
            args.df_python,
            [str(HERE / "p114_browser_joint_probe.py")],
            "joint-proof.log",
            {
                "PYTHONPATH": str(args.df_server),
                "P114_SYNTHETIC_CONFIRM": "YES",
                "ZENS_ADMIN_PASSWORD": owner_password,
                "P114_DF_ORIGIN": df_origin,
                "P114_ZENS_ORIGIN": go_origin,
                "P114_META_PORT": str(dfpg),
                "P114_META_SUPER_DSN": f"postgresql://postgres:{passwords['df-pg']}@127.0.0.1:{dfpg}/postgres",
                "P114_PROBE_DATA": str(root / "df-data"),
                "P114_RUN_ROOT": str(root),
                "P114_EXTENSION_DIR": str(args.extensions),
                "P114_DF_WEB": str(args.df_dist),
                "P114_NODE": str(args.node),
                "P114_PLAYWRIGHT": str(args.playwright),
                "P114_CHROMIUM": str(args.chromium),
            },
        )
        if probe.wait(timeout=360):
            raise RuntimeError("component probe failed; private evidence in joint-proof.log")
        rows = []
        for line in (root / "zens.log").read_text().splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
        upserts = [
            row
            for row in rows
            if row.get("method") == "POST" and row.get("path", "").endswith("/records/upsert")
        ]
        if (
            len(upserts) != 1
            or upserts[0].get("status") != 200
            or upserts[0].get("token_type") != "sa"
        ):
            raise RuntimeError("actual upstream request count/status unexpected")
        print("PASS actual Go access log exactly one service-account upsert POST HTTP200")
    finally:
        cleanup_errors = []
        for proc in reversed(processes):
            try:
                stop_process(proc)
            except (OSError, subprocess.SubprocessError):
                cleanup_errors.append("service stop")
        for cluster in reversed(started):
            if (cluster / "postmaster.pid").exists():
                try:
                    run_pg(
                        "pg_ctl", "-D", str(cluster), "-m", "fast", "-w", "stop", log="pg-stop.log"
                    )
                except (OSError, subprocess.SubprocessError):
                    cleanup_errors.append("PG stop")
            if (cluster / "postmaster.pid").exists():
                cleanup_errors.append("PG still has postmaster.pid")
        if cleanup_errors:
            raise RuntimeError("cleanup incomplete: " + ", ".join(cleanup_errors))


def main() -> None:
    args = options()
    old_umask = os.umask(0o077)
    try:
        with reserve_ports(args.base_port):
            root = Path(tempfile.mkdtemp(prefix="p114-component-", dir=args.output_parent))
            print("Private synthetic evidence directory:", root, flush=True)
            run(args, root)
    finally:
        os.umask(old_umask)


if __name__ == "__main__":

    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGINT, interrupt)
    try:
        main()
    except (Exception, KeyboardInterrupt) as exc:
        # subprocess exception repr can contain command arguments. Never echo it.
        print("FAIL P114 component:", type(exc).__name__)
        raise SystemExit(1) from None
