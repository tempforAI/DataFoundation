"""Deployment environment generation, no secrets in output and no overwrites."""

from __future__ import annotations

import base64
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(ROOT / "scripts/init-env.sh"), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.req("14:14-12")
def test_env_generation_and_refuse_overwrite(tmp_path: Path) -> None:
    out = tmp_path / ".env"
    args = (
        "--non-interactive",
        "--mode",
        "single",
        "--tier",
        "1",
        "--public-url",
        "http://127.0.0.1:8700",
        "--zens-url",
        "http://127.0.0.1:8080",
        "--no-worker",
        "--output",
        str(out),
    )
    done = run(*args)
    assert done.returncode == 0, done.stderr
    assert os.stat(out).st_mode & 0o777 == 0o600
    data = out.read_text()
    vals = dict(
        line.split("=", 1) for line in data.splitlines() if re.match(r"^[A-Z][A-Z0-9_]*=", line)
    )
    assert vals["COMPOSE_PROFILES"] == "pg"
    assert vals["DF_JOBS_EMBEDDED"] == "true"
    assert len(base64.b64decode(vals["DF_MASTER_KEY"], validate=True)) == 32
    assert vals["DF_MASTER_KEY"] != vals["DF_BACKUP_KEY"]
    assert all(
        re.fullmatch(r"[a-f0-9]{48}", vals[k])
        for k in ("DF_PG_APP_PASSWORD", "DF_PG_OWNER_PASSWORD")
    )
    assert all(
        vals[k] not in done.stdout + done.stderr
        for k in ("DF_MASTER_KEY", "DF_BACKUP_KEY", "DF_PG_APP_PASSWORD", "DF_PG_OWNER_PASSWORD")
    )
    assert run(*args).returncode != 0
    assert out.read_text() == data


@pytest.mark.req("14:14-12")
def test_env_rejects_nonlocal_zen_http_and_tier2_no_worker(tmp_path: Path) -> None:
    args = (
        "--non-interactive",
        "--mode",
        "single",
        "--tier",
        "2",
        "--public-url",
        "https://df.example.test",
        "--zens-url",
        "http://zens.example.test",
        "--output",
        str(tmp_path / ".env"),
    )
    assert run(*args).returncode != 0
    assert not (tmp_path / ".env").exists()
    assert run(*args, "--no-worker").returncode != 0


@pytest.mark.req("14:14-12")
def test_example_is_generated() -> None:
    got = run("--example")
    assert got.returncode == 0
    assert got.stdout.encode() == (ROOT / "deploy/.env.example").read_bytes()
