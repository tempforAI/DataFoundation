#!/usr/bin/env python3
"""True Compose render only; does not start, stop, or change any external project."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
JOINT = ROOT / "deploy/joint"
PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):\?")

def render(project: str, files: list[Path], values: dict[str, str]) -> dict[str, Any]:
    docker = shutil.which("docker")
    if docker is None:
        raise RuntimeError("Docker CLI/Compose required")
    # Synthetic placeholders only; no production .env or database credentials imported.
    required = {key for file in files for key in PATTERN.findall(file.read_text())}
    vals = {k: "synthetic-placeholder" for k in required} | values
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as f:
        f.write("".join(f"{key}={value}\n" for key, value in vals.items()))
        f.flush()
        args = [docker, "compose", "--env-file", f.name, "--project-name", project]
        for file in files:
            args += ["-f", str(file)]
        env = {"PATH": "/usr/bin:/bin:/usr/local/bin"}
        if "DOCKER_CONFIG" in os.environ:
            env["DOCKER_CONFIG"] = os.environ["DOCKER_CONFIG"]
        done = subprocess.run(args + ["config", "--format", "json"], env=env,
                              capture_output=True, check=False)
        if done.returncode:
            raise RuntimeError("joint Compose render failed: " + project)
        return json.loads(done.stdout)

def footprint(config: dict[str, Any]) -> tuple[set[str], set[str], set[str]]:
    return (
        {str(x["name"]) for x in config.get("networks", {}).values()},
        {str(x["name"]) for x in config.get("volumes", {}).values()},
        {str(p["published"]) for x in config.get("services", {}).values()
         for p in x.get("ports", []) if p.get("published")},
    )

def main() -> int:
    path = os.environ.get("JOINT_ZENS_DIR")
    if not path:
        raise RuntimeError("JOINT_ZENS_DIR must identify the separate read-only checkout/release config")
    zens = Path(path).resolve(strict=True)
    run = os.environ.get("JOINT_RUN_ID", "config-check")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,25}", run):
        raise RuntimeError("invalid joint run id")
    vals = {"JOINT_DF_ROOT": str(ROOT), "JOINT_HOST_BIND":"127.0.0.1",
            "JOINT_DF_PORT":"18700", "JOINT_ZENS_PORT":"18080", "JOINT_FAULT_PORT":"19100",
            "COMPOSE_PROFILES":"pg,worker,tools",
            "DF_DEPLOY_MODE":"single", "DF_TIER":"1",
            "DF_PUBLIC_URL":"https://df.synthetic.invalid", "DF_ZENS_URL":"https://zens.synthetic.invalid",
            "DF_MASTER_KEY":"synthetic-placeholder", "DF_BACKUP_KEY":"synthetic-placeholder"}
    df = render("df-joint-"+run, [ROOT/"deploy/docker-compose.yml", JOINT/"docker-compose.joint.df.yml"], vals)
    zfiles = [zens/"deploy/docker-compose.yml", zens/"deploy/docker-compose.test.yml", JOINT/"docker-compose.joint.zens.yml"]
    tag = os.environ.get("JOINT_ZENS_IMAGE_TAG")
    if tag:
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", tag):
            raise RuntimeError("invalid approved image tag")
        vals["JOINT_ZENS_IMAGE_TAG"] = tag
        zfiles.append(JOINT/"docker-compose.joint.zens-images.yml")
    z = render("zens-joint-"+run, zfiles, vals)
    if any(a & b for a, b in zip(footprint(df), footprint(z), strict=True)):
        raise RuntimeError("joint network, volume or host port overlap")
    print(json.dumps({"df": sorted(df["services"]), "zens": sorted(z["services"]),
                      "isolated": True, "runtime_started": False}, ensure_ascii=False))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
