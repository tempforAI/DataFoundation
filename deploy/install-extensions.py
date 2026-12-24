#!/usr/bin/env python3
"""Fetch exactly locked upstream DuckDB extension bytes at image build time."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import pathlib
import re
import urllib.request
from importlib.metadata import version

EXPECTED = {"ducklake", "excel", "httpfs", "mysql_scanner", "postgres_scanner"}
ABI = "2.0.1"


def install(
    arch: str, dev_only: str, locks: pathlib.Path, output: pathlib.Path
) -> None:
    if version("duckdb") != ABI:
        raise SystemExit("DuckDB ABI differs from locked release")
    if arch not in {"amd64", "arm64"}:
        raise SystemExit("unsupported TARGETARCH")
    platform = "linux_" + arch
    lock = locks / (
        "duckdb-extensions.lock"
        if arch == "amd64"
        else "duckdb-extensions.linux_arm64.lock"
    )
    entries: dict[str, tuple[str, str, str]] = {}
    for line in lock.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        name, commit, digest, license_name = line.split()
        if (
            name in entries
            or name not in EXPECTED
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
        ):
            raise SystemExit("invalid or duplicate locked extension")
        if not re.fullmatch(r"[a-f0-9]{10,64}", commit):
            raise SystemExit("invalid extension commit")
        entries[name] = (commit, digest, license_name)
    if set(entries) != EXPECTED:
        raise SystemExit("incomplete locked extension set")
    # Release remains blocked by unapproved statically linked LGPL dependencies
    # (mysql_scanner and the pymssql wheel). No approval is presumed.
    if dev_only != "1":
        raise SystemExit(
            "release blocked: pending LGPL license decisions; development-only build requires DF_DEV_ONLY=1"
        )
    directory = output / ("v" + ABI) / platform
    directory.mkdir(parents=True, exist_ok=True)
    for name, (_, digest, _) in entries.items():
        url = f"https://extensions.duckdb.org/v{ABI}/{platform}/{name}.duckdb_extension.gz"
        with urllib.request.urlopen(url, timeout=90) as response:
            data = gzip.decompress(response.read())
        if hashlib.sha256(data).hexdigest() != digest:
            raise SystemExit("extension binary SHA-256 mismatch: " + name)
        (directory / (name + ".duckdb_extension")).write_bytes(data)
    (output / "duckdb-extensions.lock").write_bytes(lock.read_bytes())
    print("verified locked official extension set:", platform, len(entries))


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--arch", required=True)
    p.add_argument("--dev-only", required=True)
    p.add_argument("--locks", type=pathlib.Path, required=True)
    p.add_argument("--output", type=pathlib.Path, required=True)
    args = p.parse_args()
    install(args.arch, args.dev_only, args.locks, args.output)


if __name__ == "__main__":
    main()
