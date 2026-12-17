"""以子进程运行 df-server / df-worker 入口(启动校验用例:真实退出码、真实标准错误)。"""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from tests.support.env import subprocess_env

SERVER_ROOT = Path(__file__).resolve().parents[2]
_ENTRY = {"server": "server_main", "worker": "worker_main"}


@dataclass(frozen=True)
class Outcome:
    code: int
    stdout: str
    stderr: str

    @property
    def output(self) -> str:
        return self.stdout + self.stderr


def run_entry(role: str, env: dict[str, str], timeout: float = 60) -> Outcome:
    code = (
        "import sys\n"
        f"from datafoundation.entrypoints import {_ENTRY[role]} as main\n"
        "sys.exit(main())\n"
    )
    done = subprocess.run(  # noqa: S603 — 固定解释器与固定代码
        [sys.executable, "-c", code],
        env=subprocess_env(env),
        cwd=SERVER_ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return Outcome(done.returncode, done.stdout, done.stderr)
