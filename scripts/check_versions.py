#!/usr/bin/env python3
"""版本锁核对(14 §2.1「版本锁」、02 §9、15:T-17、00 §6.1 第 0 层)。只用标准库。

核对项
  V1 server/pyproject.toml 把 duckdb 钉在 2.0.x 的精确版本、sqlglot 钉在 30.40.0(HC-09)。
  V2 两份锁文件(requirements.lock 产品、requirements-dev.lock 开发)每一项都是「名==版本」并带
     sha256 哈希;产品锁是开发锁的子集,且同名同版本同哈希(装开发环境不会悄悄换掉产品包)。
  V3 锁里的 duckdb、sqlglot 与 V1 一致;Python 下限上限把 3.12 钉住。
  V4 锁定环境(server/.venv,如存在)装的版本与开发锁逐个一致 —— 本机测试跑的就是锁定的东西。
  V5 web/package-lock.json:每个第三方包有 integrity(sha512)与官方源 resolved。
  V6 deploy/duckdb-extensions.lock(P1-19 落地后):ducklake、postgres_scanner、mysql_scanner 的
     提交号与 14 §2.1 一致,每行带 64 位 SHA-256;DuckLake 目录格式 1.1。文件未建立时只提示。
退出码:0 通过,1 有不一致,2 用法错误。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

DUCKDB_SERIES = "2.0."
SQLGLOT_VERSION = "30.40.0"
# 14 §2.1 表:扩展名 → 锁定提交号前缀。
EXTENSION_COMMITS = {
    "ducklake": "08089b16dc",
    "postgres_scanner": "8b9d0bbe8d",
    "mysql_scanner": "e04d8eef94",
}
DUCKLAKE_FORMAT = "1.1"
NPM_REGISTRY = "https://registry.npmjs.org/"
VENV_TOOLING = {"pip", "setuptools", "wheel"}


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_lock(path: Path, problems: list[str]) -> dict[str, tuple[str, tuple[str, ...]]]:
    """锁文件 → {规范名: (版本, 排序后的哈希)};格式问题记进 problems。"""
    entries: dict[str, tuple[str, list[str]]] = {}
    current = ""
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("--hash="):
            digest = re.fullmatch(r"--hash=sha256:([0-9a-f]{64})(\s*\\)?", line)
            if not digest or not current:
                problems.append(f"{path.name}:{number} 哈希行格式不对")
                continue
            entries[current][1].append(digest.group(1))
            continue
        match = re.fullmatch(
            r"([A-Za-z0-9_.\-]+(?:\[[^\]]+\])?)==([0-9A-Za-z.+!\-]+)(\s*;[^\\]*)?\s*\\?", line
        )
        if not match:
            problems.append(f"{path.name}:{number} 不是「名==版本」形式:{line[:60]}")
            current = ""
            continue
        current = canonical(match.group(1).split("[")[0])
        entries[current] = (match.group(2), [])
    result = {}
    for name, (version, hashes) in entries.items():
        if not hashes:
            problems.append(f"{path.name}:{name}=={version} 没有 sha256 哈希")
        result[name] = (version, tuple(sorted(hashes)))
    return result


def check_pyproject(server: Path, problems: list[str]) -> None:
    data = tomllib.loads((server / "pyproject.toml").read_text(encoding="utf-8"))
    project = data.get("project", {})
    deps = {
        canonical(re.split(r"[<>=!~ \[;]", d, maxsplit=1)[0]): d
        for d in project.get("dependencies", [])
    }
    duck = deps.get("duckdb", "")
    if not re.fullmatch(r"duckdb==2\.0\.\d+", duck.replace(" ", "")):
        problems.append(f"V1 pyproject 的 duckdb 必须精确钉在 2.0.x:{duck or '缺失'}")
    glot = deps.get("sqlglot", "")
    if glot.replace(" ", "") != f"sqlglot=={SQLGLOT_VERSION}":
        problems.append(f"V1 pyproject 的 sqlglot 必须是 =={SQLGLOT_VERSION}:{glot or '缺失'}")
    requires = project.get("requires-python", "").replace(" ", "")
    if requires != ">=3.12,<3.13":
        problems.append(f"V3 requires-python 应把 3.12 钉住(>=3.12,<3.13):{requires or '缺失'}")


def check_locks(server: Path, problems: list[str]) -> dict[str, tuple[str, tuple[str, ...]]]:
    product = parse_lock(server / "requirements.lock", problems)
    dev = parse_lock(server / "requirements-dev.lock", problems)
    for name, entry in product.items():
        if name not in dev:
            problems.append(f"V2 产品锁的 {name} 不在开发锁里")
        elif dev[name] != entry:
            problems.append(f"V2 {name}:产品锁与开发锁的版本或哈希不一致")
    duck = product.get("duckdb", ("缺失", ()))[0]
    if not duck.startswith(DUCKDB_SERIES):
        problems.append(f"V3 锁里的 duckdb 不在 2.0.x:{duck}")
    pyproject_duck = re.search(
        r'"duckdb==([^"]+)"', (server / "pyproject.toml").read_text(encoding="utf-8")
    )
    if pyproject_duck and pyproject_duck.group(1) != duck:
        problems.append(f"V3 锁里的 duckdb {duck} 与 pyproject {pyproject_duck.group(1)} 不一致")
    glot = product.get("sqlglot", ("缺失", ()))[0]
    if glot != SQLGLOT_VERSION:
        problems.append(f"V3 锁里的 sqlglot 是 {glot},应为 {SQLGLOT_VERSION}")
    return dev


def check_venv(
    server: Path, dev: dict[str, tuple[str, tuple[str, ...]]], problems: list[str]
) -> str:
    sites = sorted((server / ".venv").glob("lib/python3*/site-packages"))
    if not sites:
        return "V4 锁定环境 server/.venv 不存在,跳过环境核对(闸门里由安装步骤保证)"
    if not sites[0].parent.name.startswith("python3.12"):
        problems.append(f"V4 锁定环境的 Python 不是 3.12:{sites[0].parent.name}")
    installed: dict[str, str] = {}
    for meta in sites[0].glob("*.dist-info/METADATA"):
        head = meta.read_text(encoding="utf-8", errors="replace").split("\n\n", 1)[0]
        name = re.search(r"^Name: (.+)$", head, re.M)
        version = re.search(r"^Version: (.+)$", head, re.M)
        if name and version:
            installed[canonical(name.group(1).strip())] = version.group(1).strip()
    for name, (version, _) in dev.items():
        if installed.get(name) != version:
            problems.append(
                f"V4 环境里 {name} 是 {installed.get(name, '未安装')},锁文件是 {version}"
            )
    for name in sorted(set(installed) - set(dev) - VENV_TOOLING):
        problems.append(f"V4 环境里有锁文件之外的包 {name}=={installed[name]}")
    return f"V4 锁定环境 {len(dev)} 个包与开发锁一致" if not problems else "V4 见上"


def check_npm(root: Path, problems: list[str]) -> str:
    lock = root / "web" / "package-lock.json"
    if not lock.exists():
        problems.append("V5 缺 web/package-lock.json")
        return ""
    data = json.loads(lock.read_text(encoding="utf-8"))
    if data.get("lockfileVersion") != 3:
        problems.append(
            f"V5 package-lock.json lockfileVersion 应为 3:{data.get('lockfileVersion')}"
        )
    count = 0
    for key, info in data.get("packages", {}).items():
        if not key or info.get("link"):
            continue
        count += 1
        if not str(info.get("integrity", "")).startswith("sha512-"):
            problems.append(f"V5 {key} 缺 sha512 完整性校验")
        if not str(info.get("resolved", "")).startswith(NPM_REGISTRY):
            problems.append(f"V5 {key} 的来源不是官方源:{str(info.get('resolved', ''))[:60]}")
    return f"V5 前端锁 {count} 个包都有完整性校验与官方源"


def check_extensions(root: Path, problems: list[str]) -> str:
    lock = root / "deploy" / "duckdb-extensions.lock"
    if not lock.exists():
        return "V6 deploy/duckdb-extensions.lock 尚未建立(P1-19 落地后核对 14 §2.1 的三个提交号)"
    seen: dict[str, str] = {}
    fmt = ""
    for line in lock.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        format_line = re.fullmatch(r"#\s*ducklake-format\s*[:=]\s*(\S+)", stripped)
        if format_line:
            fmt = format_line.group(1)
            continue
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) < 4 or not re.fullmatch(r"[0-9a-f]{64}", parts[2]):
            problems.append(f"V6 扩展锁行格式不对(扩展名 版本 sha256 许可证):{stripped[:60]}")
            continue
        seen[parts[0]] = parts[1]
    for name, commit in EXTENSION_COMMITS.items():
        if name not in seen:
            problems.append(f"V6 扩展锁缺 {name}")
        elif not seen[name].startswith(commit):
            problems.append(f"V6 {name} 锁定为 {seen[name]},14 §2.1 要求 {commit}")
    if fmt != DUCKLAKE_FORMAT:
        problems.append(
            f"V6 DuckLake 目录格式应为 {DUCKLAKE_FORMAT}"
            f"(行「# ducklake-format: 1.1」):{fmt or '缺失'}"
        )
    return f"V6 扩展锁 {len(seen)} 项"


def run(root: Path, check_env: bool = True) -> int:
    server = root / "server"
    problems: list[str] = []
    notes: list[str] = []
    check_pyproject(server, problems)
    dev = check_locks(server, problems)
    if check_env:
        notes.append(check_venv(server, dev, problems))
    notes.append(check_npm(root, problems))
    notes.append(check_extensions(root, problems))
    for note in filter(None, notes):
        print(f"  {note}")
    if problems:
        print("版本锁核对失败:")
        for line in problems:
            print(f"  - {line}")
        return 1
    print(f"版本锁核对通过(duckdb {dev.get('duckdb', ('?',))[0]}、sqlglot {SQLGLOT_VERSION})。")
    return 0


def _write_sample(
    root: Path,
    *,
    duck: str = "2.0.1",
    glot: str = SQLGLOT_VERSION,
    hashed: bool = True,
    integrity: bool = True,
    ext_commit: str = "08089b16dc",
) -> None:
    server = root / "server"
    server.mkdir(parents=True, exist_ok=True)
    (server / "pyproject.toml").write_text(
        '[project]\nname = "x"\nrequires-python = ">=3.12,<3.13"\n'
        f'dependencies = ["duckdb=={duck}", "sqlglot=={glot}"]\n',
        encoding="utf-8",
    )

    def hashes(char: str) -> str:
        return " \\\n    --hash=sha256:" + char * 64 if hashed else ""

    lock = f"duckdb=={duck}{hashes('a')}\nsqlglot=={glot}{hashes('b')}\n"
    (server / "requirements.lock").write_text(lock, encoding="utf-8")
    (server / "requirements-dev.lock").write_text(lock, encoding="utf-8")
    (root / "web").mkdir(exist_ok=True)
    pkg = {"version": "1.0.0", "resolved": NPM_REGISTRY + "a/-/a-1.0.0.tgz"}
    if integrity:
        pkg["integrity"] = "sha512-x"
    (root / "web" / "package-lock.json").write_text(
        json.dumps({"lockfileVersion": 3, "packages": {"": {}, "node_modules/a": pkg}}),
        encoding="utf-8",
    )
    (root / "deploy").mkdir(exist_ok=True)
    rows = [f"{ext_commit if n == 'ducklake' else c} " for n, c in EXTENSION_COMMITS.items()]
    body = "# ducklake-format: 1.1\n" + "".join(
        f"{n} {r.strip()} {'c' * 64} MIT\n" for n, r in zip(EXTENSION_COMMITS, rows, strict=True)
    )
    (root / "deploy" / "duckdb-extensions.lock").write_text(body, encoding="utf-8")


def self_test() -> int:
    import contextlib
    import io

    cases = {
        "干净样本通过": ({}, 0),
        "duckdb 不在 2.0.x 判失败": ({"duck": "1.4.2"}, 1),
        "sqlglot 漂移判失败": ({"glot": "30.41.0"}, 1),
        "锁文件缺哈希判失败": ({"hashed": False}, 1),
        "前端包缺完整性判失败": ({"integrity": False}, 1),
        "扩展提交号漂移判失败": ({"ext_commit": "deadbeef00"}, 1),
    }
    failed = []
    for name, (kwargs, expected) in cases.items():
        with tempfile.TemporaryDirectory(prefix="df-versions-selftest-") as tmp:
            _write_sample(Path(tmp), **kwargs)  # type: ignore[arg-type]
            with contextlib.redirect_stdout(io.StringIO()):
                rc = run(Path(tmp), check_env=False)
        if rc != expected:
            failed.append(f"{name}(得到 {rc})")
    if failed:
        print("check_versions 自测失败:" + "、".join(failed))
        return 1
    print(f"check_versions 自测通过({len(cases)} 项)")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="版本锁核对(14 §2.1)")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    return self_test() if args.self_test else run(ROOT)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
