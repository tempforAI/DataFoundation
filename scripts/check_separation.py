#!/usr/bin/env python3
"""数据基座侧分离守卫(16 §3.5;SEP-1.5、SEP-1.6、SEP-1.7、SEP-1.8)。只用 Python 标准库。

用法
  python3 scripts/check_separation.py all [--json]                 R1–R4,本机闸门每次提交
  python3 scripts/check_separation.py copy --zens-dir <检出> [--json]  R5,期闸门(联调环境)
  python3 scripts/check_separation.py --self-test
规则(细节见 16 §3.5 表)
  R1 依赖清单不含主程序标识、不含 file:/link:/git+/本地路径依赖
  R2 Python 语法树导入与前端导入说明符不指向主程序、不越出仓库;不追加 sys.path
  R3 没有 .gitmodules;已跟踪符号链接指向仓库内;配置文件里的路径不越出仓库
  R4 调主程序的客户端只在 bridge 内构造;主程序路径只出现在 bridge 的路径常量模块,且值在允许清单
  R5 规整化后连续 8 行窗口的 SHA-256 求交【16 假设 A5】;只输出位置与摘要,绝不输出代码原文
退出码:0 通过;1 有违规或疑似;2 用法或环境错误(copy 没给 --zens-dir 也是 2)。
扫描集合 = git 跟踪文件 + 未被忽略的未跟踪文件
(新文件提交前就被看见;.venv、node_modules 等被忽略的不看)。
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import posixpath
import re
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ALLOW_FILE = "scripts/separation-allow.json"
WINDOW = 8
SOURCE_SUFFIXES = (".py", ".ts", ".tsx", ".js", ".mjs", ".go", ".sql")
CONFIG_GLOBS = (
    "server/pyproject.toml",
    "web/vite.config.*",
    "web/tsconfig*.json",
    "web/vitest.config.*",
)
OUTSIDE_PREFIXES = (
    "/home/",
    "/Users/",
    "/root/",
    "/mnt/",
    "/opt/",
    "/tmp/",  # noqa: S108 这里是「配置里出现即违规」的仓库外前缀,不是在用临时目录
    "/var/",
    "/srv/",
    "~/",
)
BAD_DEP_PREFIXES = (
    "file:",
    "link:",
    "git+",
    "git:",
    "github:",
    "gitlab:",
    "bitbucket:",
    "/",
    "./",
    "../",
    "~/",
)


@dataclass
class Finding:
    rule: str
    code: str
    path: str
    line: int
    message: str

    def render(self) -> str:
        return f"{self.rule} {self.code} {self.path}:{self.line} {self.message}"


class UsageError(Exception):
    pass


# ---------------------------------------------------------------- 公用


def repo_files(root: Path) -> list[str]:
    try:
        out = subprocess.run(
            [
                "git",
                "-c",
                "core.quotepath=false",
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            cwd=root,
            check=True,
            capture_output=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise UsageError(f"{root} 不是 git 仓库或 git 不可用:{exc}") from exc
    return sorted({p for p in out.decode("utf-8").split("\0") if p and (root / p).is_file()})


def load_allow(root: Path) -> dict[str, object]:
    path = root / ALLOW_FILE
    if not path.exists():
        raise UsageError(f"缺允许清单 {ALLOW_FILE}")
    return json.loads(path.read_text(encoding="utf-8"))


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def identifiers(allow: dict[str, object]) -> set[str]:
    ids = allow.get("zens_identifiers", {})
    if not isinstance(ids, dict):
        raise UsageError("允许清单的 zens_identifiers 必须是对象")
    return {canonical(v) for values in ids.values() for v in values}


def inside(root: Path, base_dir: str, target: str) -> bool:
    """target(相对 base_dir 或绝对)规整后是否仍在仓库内。"""
    if target.startswith("/") or target.startswith("~"):
        return False
    joined = posixpath.normpath(posixpath.join(base_dir, target))
    return not (joined == ".." or joined.startswith("../"))


# ---------------------------------------------------------------- R1 依赖


def _dep_name(spec: str) -> str:
    return canonical(re.split(r"[<>=!~ \[;@(]", spec.strip(), maxsplit=1)[0])


def r1_python(root: Path, ids: set[str], out: list[Finding]) -> None:
    pyproject = root / "server" / "pyproject.toml"
    if pyproject.exists():
        project = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("project", {})
        specs = list(project.get("dependencies", []))
        for extra in project.get("optional-dependencies", {}).values():
            specs += extra
        for spec in specs:
            if _dep_name(spec) in ids:
                out.append(
                    Finding(
                        "R1",
                        "SEP-1.5",
                        "server/pyproject.toml",
                        0,
                        f"依赖了主程序包 {_dep_name(spec)}",
                    )
                )
            if re.search(r"@\s*(file:|git\+|\.{0,2}/)", spec):
                out.append(
                    Finding(
                        "R1",
                        "SEP-1.5",
                        "server/pyproject.toml",
                        0,
                        f"依赖指向仓库外来源:{_dep_name(spec)}",
                    )
                )
    for lock in sorted((root / "server").glob("requirements*.lock")):
        rel = lock.relative_to(root).as_posix()
        for number, line in enumerate(lock.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", "--hash")):
                continue
            if (
                stripped.startswith(("-e", "--editable", "file:", "git+", "./", "../", "/"))
                or " @ " in stripped
            ):
                out.append(Finding("R1", "SEP-1.5", rel, number, "锁文件里有本地路径或 VCS 依赖"))
            elif _dep_name(stripped) in ids:
                out.append(
                    Finding(
                        "R1", "SEP-1.5", rel, number, f"锁文件里有主程序包 {_dep_name(stripped)}"
                    )
                )


def r1_web(root: Path, ids: set[str], out: list[Finding]) -> None:
    package = root / "web" / "package.json"
    if package.exists():
        data = json.loads(package.read_text(encoding="utf-8"))
        for section in (
            "dependencies",
            "devDependencies",
            "optionalDependencies",
            "peerDependencies",
        ):
            for name, spec in data.get(section, {}).items():
                if canonical(name) in ids:
                    out.append(
                        Finding(
                            "R1",
                            "SEP-1.5",
                            "web/package.json",
                            0,
                            f"{section} 依赖了主程序包 {name}",
                        )
                    )
                if str(spec).startswith(BAD_DEP_PREFIXES) or "://" in str(spec):
                    out.append(
                        Finding(
                            "R1", "SEP-1.5", "web/package.json", 0, f"{name} 不是注册表版本依赖"
                        )
                    )
    lock = root / "web" / "package-lock.json"
    if lock.exists():
        data = json.loads(lock.read_text(encoding="utf-8"))
        for key, info in data.get("packages", {}).items():
            if not key:
                continue
            name = key.split("node_modules/")[-1]
            resolved = str(info.get("resolved", ""))
            if canonical(name) in ids:
                out.append(
                    Finding(
                        "R1", "SEP-1.5", "web/package-lock.json", 0, f"锁文件里有主程序包 {name}"
                    )
                )
            if info.get("link") or resolved.startswith(("file:", "git+", "git:", "github:")):
                out.append(
                    Finding(
                        "R1", "SEP-1.5", "web/package-lock.json", 0, f"{name} 来自本地路径或 VCS"
                    )
                )


# ---------------------------------------------------------------- R2 导入

IMPORT_SPEC = re.compile(
    r"""(?:\bfrom\s+|\bimport\s*\(\s*|\bimport\s+|\brequire\s*\(\s*)['"]([^'"]+)['"]"""
)


def _is_sys_path_mutation(node: ast.AST) -> bool:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        target = node.func.value
        return (
            node.func.attr in ("append", "insert", "extend")
            and isinstance(target, ast.Attribute)
            and target.attr == "path"
            and isinstance(target.value, ast.Name)
            and target.value.id == "sys"
        )
    if isinstance(node, (ast.Assign, ast.AugAssign)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        return any(isinstance(t, ast.Attribute) and ast.unparse(t) == "sys.path" for t in targets)
    return False


def r2_python(root: Path, files: list[str], ids: set[str], out: list[Finding]) -> None:
    for rel in files:
        if not (rel.startswith("server/") and rel.endswith(".py")):
            continue
        try:
            tree = ast.parse((root / rel).read_text(encoding="utf-8"), filename=rel)
        except SyntaxError as exc:
            out.append(Finding("R2", "SEP-1.6", rel, exc.lineno or 0, "语法错误,无法分析导入"))
            continue
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules = [node.module]
            for module in modules:
                if canonical(module.split(".")[0]) in ids:
                    out.append(
                        Finding(
                            "R2",
                            "SEP-1.6",
                            rel,
                            node.lineno,
                            f"导入主程序模块 {module.split('.')[0]}",
                        )
                    )
            if _is_sys_path_mutation(node):
                out.append(
                    Finding("R2", "SEP-1.6", rel, getattr(node, "lineno", 0), "修改 sys.path")
                )


def r2_web(root: Path, files: list[str], ids: set[str], out: list[Finding]) -> None:
    for rel in files:
        if not (rel.startswith("web/src/") and rel.endswith((".ts", ".tsx"))):
            continue
        text = (root / rel).read_text(encoding="utf-8")
        for match in IMPORT_SPEC.finditer(text):
            spec = match.group(1)
            line = text.count("\n", 0, match.start()) + 1
            if spec.startswith("."):
                if not inside(root, posixpath.dirname(rel), spec) or not posixpath.normpath(
                    posixpath.join(posixpath.dirname(rel), spec)
                ).startswith("web/"):
                    out.append(Finding("R2", "SEP-1.6", rel, line, "相对导入越出 web/"))
                continue
            if spec.startswith(("/", "~", "file:")):
                out.append(Finding("R2", "SEP-1.6", rel, line, "导入绝对路径"))
                continue
            parts = spec.split("/")
            package = "/".join(parts[:2]) if spec.startswith("@") else parts[0]
            if canonical(package) in ids or canonical(package.lstrip("@")) in ids:
                out.append(Finding("R2", "SEP-1.6", rel, line, f"导入主程序包 {package}"))


# ---------------------------------------------------------------- R3 路径


def r3(root: Path, files: list[str], out: list[Finding]) -> None:
    if (root / ".gitmodules").exists():
        out.append(Finding("R3", "SEP-1.6", ".gitmodules", 0, "仓库有子模块"))
    staged = subprocess.run(
        ["git", "-c", "core.quotepath=false", "ls-files", "-s", "-z"],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout.decode("utf-8")
    for entry in filter(None, staged.split("\0")):
        meta, path = entry.split("\t", 1)
        mode, blob, _ = meta.split()
        if mode == "160000":
            out.append(Finding("R3", "SEP-1.6", path, 0, "跟踪了子模块提交"))
        if mode != "120000":
            continue
        target = subprocess.run(
            ["git", "cat-file", "-p", blob], cwd=root, check=True, capture_output=True
        ).stdout.decode("utf-8")
        if not inside(root, posixpath.dirname(path), target):
            out.append(Finding("R3", "SEP-1.6", path, 0, "符号链接指向仓库外"))
    tracked = set(files)
    configs = sorted(
        {p.relative_to(root).as_posix() for g in CONFIG_GLOBS for p in root.glob(g)} & tracked
    )
    for rel in configs:
        text = (root / rel).read_text(encoding="utf-8")
        for match in re.finditer(r"""['"]([^'"\n]{1,300})['"]""", text):
            value = match.group(1)
            line = text.count("\n", 0, match.start()) + 1
            if value.startswith(OUTSIDE_PREFIXES) or re.match(r"^[A-Za-z]:\\", value):
                out.append(Finding("R3", "SEP-1.6", rel, line, "配置里有仓库外绝对路径"))
            elif value.startswith("../") and not inside(root, posixpath.dirname(rel), value):
                out.append(Finding("R3", "SEP-1.6", rel, line, "配置里的相对路径越出仓库"))


# ---------------------------------------------------------------- R4 调用面


def _path_allowed(value: str, patterns: list[str]) -> bool:
    for pattern in patterns:
        if (
            pattern.endswith("*")
            and value.startswith(pattern[:-1])
            and len(value) > len(pattern) - 1
        ):
            return True
        if value == pattern:
            return True
    return False


def _mentions_zens(node: ast.Call) -> bool:
    text = ast.unparse(node).lower()
    return "zens" in text


def r4(root: Path, files: list[str], allow: dict[str, object], out: list[Finding]) -> None:
    client_pkg = str(allow["client_package"])
    constants = str(allow["path_constants_module"])
    markers = list(allow["zens_path_markers"])  # type: ignore[call-overload]
    patterns = list(allow["zens_path_allow"])  # type: ignore[call-overload]
    for rel in files:
        if not (rel.startswith("server/datafoundation/") and rel.endswith(".py")):
            continue
        tree = ast.parse((root / rel).read_text(encoding="utf-8"), filename=rel)
        in_bridge = rel.startswith(client_pkg)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and not in_bridge:
                name = ast.unparse(node.func).split(".")[-1]
                if name in (
                    "Client",
                    "AsyncClient",
                    "ZensClient",
                    "HTTPConnection",
                    "HTTPSConnection",
                ) and _mentions_zens(node):
                    out.append(
                        Finding(
                            "R4", "SEP-1.7", rel, node.lineno, "在 bridge 之外构造调主程序的客户端"
                        )
                    )
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                continue
            value = node.value
            if "/internal/" in value:
                out.append(
                    Finding("R4", "SEP-1.7", rel, node.lineno, "出现主程序内部路径 /internal/")
                )
                continue
            if not any(marker in value for marker in markers):
                continue
            if rel != constants:
                out.append(
                    Finding(
                        "R4", "SEP-1.7", rel, node.lineno, "主程序路径不在 bridge 路径常量模块里"
                    )
                )
            elif not _path_allowed(value, patterns):
                out.append(
                    Finding("R4", "SEP-1.7", rel, node.lineno, "路径常量不在 SEP-1.7 允许清单")
                )


def check_all(root: Path) -> list[Finding]:
    allow = load_allow(root)
    ids = identifiers(allow)
    files = repo_files(root)
    findings: list[Finding] = []
    r1_python(root, ids, findings)
    r1_web(root, ids, findings)
    r2_python(root, files, ids, findings)
    r2_web(root, files, ids, findings)
    r3(root, files, findings)
    r4(root, files, allow, findings)
    return findings


# ---------------------------------------------------------------- R5 复制检测

LINE_COMMENT = {
    ".py": "#",
    ".sql": "--",
    ".ts": "//",
    ".tsx": "//",
    ".js": "//",
    ".mjs": "//",
    ".go": "//",
}


def normalized_lines(text: str, suffix: str) -> list[tuple[int, str]]:
    """按 16 §3.5 R5 规整化;返回 (原行号, 规整后文本)。"""
    if suffix != ".py":
        text = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), text, flags=re.S)
    marker = LINE_COMMENT[suffix]
    result = []
    for number, raw in enumerate(text.splitlines(), start=1):
        position = raw.find(marker)
        line = raw[:position] if position >= 0 else raw
        line = re.sub(r"\s+", " ", line.strip())
        if not line or re.fullmatch(r"[\W_]+", line):
            continue
        if re.match(r"^(import|from|package)\b", line):
            continue
        result.append((number, line))
    return result


def windows(root: Path, files: list[str]) -> dict[str, list[tuple[str, int, int]]]:
    """窗口摘要 → [(路径, 起行, 止行)]。"""
    table: dict[str, list[tuple[str, int, int]]] = {}
    for rel in files:
        suffix = Path(rel).suffix
        if suffix not in SOURCE_SUFFIXES:
            continue
        try:
            text = (root / rel).read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        lines = normalized_lines(text, suffix)
        for index in range(len(lines) - WINDOW + 1):
            chunk = lines[index : index + WINDOW]
            digest = hashlib.sha256("\n".join(t for _, t in chunk).encode("utf-8")).hexdigest()
            table.setdefault(digest, []).append((rel, chunk[0][0], chunk[-1][0]))
    return table


def _excluded(rel: str, prefixes: list[str], manifest_dirs: set[str]) -> bool:
    return rel.startswith(tuple(prefixes)) or any(rel.startswith(d) for d in manifest_dirs)


def check_copy(root: Path, zens_dir: Path) -> list[Finding]:
    if not zens_dir.is_dir():
        raise UsageError(f"--zens-dir 不是目录:{zens_dir}")
    allow = load_allow(root)
    excludes = list(allow.get("copy_exclude", []))  # type: ignore[call-overload]
    allowed_digests = {str(e["digest"]) for e in allow.get("copy_allow", [])}  # type: ignore[index, union-attr]
    df_files = [f for f in repo_files(root) if not _excluded(f, excludes, set())]
    zens_files = repo_files(zens_dir)
    # 主程序仓库里协议样例的导出副本带 MANIFEST.sha256(17 §4),那本来就该与本仓库相同,不参与。
    manifests = {posixpath.dirname(f) + "/" for f in zens_files if f.endswith("MANIFEST.sha256")}
    zens_files = [f for f in zens_files if not _excluded(f, excludes, manifests)]
    ours, theirs = windows(root, df_files), windows(zens_dir, zens_files)
    pairs: dict[tuple[str, str], list[tuple[int, int, int, int, str]]] = {}
    for digest in sorted(set(ours) & set(theirs) - allowed_digests):
        for df_path, a, b in ours[digest]:
            for z_path, c, d in theirs[digest]:
                pairs.setdefault((df_path, z_path), []).append((a, b, c, d, digest))
    findings = []
    for (df_path, z_path), spans in sorted(pairs.items()):
        spans.sort()
        merged: list[list[object]] = []
        for a, b, c, d, digest in spans:
            if merged and a <= int(merged[-1][1]) + 1:  # type: ignore[call-overload]
                merged[-1][1] = max(int(merged[-1][1]), b)  # type: ignore[call-overload]
                merged[-1][3] = max(int(merged[-1][3]), d)  # type: ignore[call-overload]
            else:
                merged.append([a, b, c, d, digest])
        for a, b, c, d, digest in merged:
            findings.append(
                Finding(
                    "R5",
                    "SEP-1.8",
                    df_path,
                    int(a),  # type: ignore[call-overload]
                    f"行 {a}-{b} ↔ ZenS {z_path}:{c}-{d} 窗口摘要 {str(digest)[:16]}",
                )
            )
    return findings


# ---------------------------------------------------------------- 输出与入口


def emit(findings: list[Finding], as_json: bool, mode: str) -> int:
    if as_json:
        print(
            json.dumps(
                {"mode": mode, "violations": [asdict(f) for f in findings]},
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        for finding in findings:
            print(finding.render())
        verdict = "通过" if not findings else f"{len(findings)} 项违规或疑似"
        print(f"check_separation {mode}:{verdict}")
    return 1 if findings else 0


def _git_init(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _clean_sample(root: Path) -> None:
    _git_init(root)
    allow = json.loads((ROOT / ALLOW_FILE).read_text(encoding="utf-8"))
    _write(root, ALLOW_FILE, json.dumps(allow, ensure_ascii=False))
    _write(root, "server/pyproject.toml", '[project]\nname = "x"\ndependencies = ["httpx>=0.29"]\n')
    _write(
        root, "server/requirements.lock", "httpx==0.29.0 \\\n    --hash=sha256:" + "a" * 64 + "\n"
    )
    _write(root, "web/package.json", json.dumps({"dependencies": {"react": "18.3.1"}}))
    _write(
        root,
        "web/package-lock.json",
        json.dumps(
            {
                "packages": {
                    "": {},
                    "node_modules/react": {
                        "version": "18.3.1",
                        "resolved": "https://registry.npmjs.org/react/-/react-18.3.1.tgz",
                    },
                }
            }
        ),
    )
    _write(root, "web/src/main.ts", "import React from 'react';\nimport { a } from './app/a';\n")
    _write(root, "web/src/app/a.ts", "export const a = 1;\n")
    _write(
        root,
        "server/datafoundation/bridge/paths.py",
        'TOKEN = "/api/v1/oauth/token"\nOPEN_CATALOG = "/api/v1/open/catalog"\n',
    )
    _write(
        root,
        "server/datafoundation/bridge/client.py",
        "import httpx\n\ndef make(zens_url: str) -> httpx.Client:\n"
        "    return httpx.Client(base_url=zens_url)\n",
    )
    body = "".join(f"value_{i} = compute({i}) + offset_{i}\n" for i in range(12))
    _write(root, "server/datafoundation/engine/calc.py", body)


PLANTS = {
    "R1 pyproject 依赖主程序包": lambda r: _write(
        r, "server/pyproject.toml", '[project]\nname = "x"\ndependencies = ["zens_agent>=1"]\n'
    ),
    "R1 前端 file: 依赖": lambda r: _write(
        r, "web/package.json", json.dumps({"dependencies": {"ui": "file:../../other/ui"}})
    ),
    "R1 锁文件 VCS 依赖": lambda r: _write(
        r, "server/requirements.lock", "x @ git+https://example.invalid/x\n"
    ),
    "R2 导入主程序模块": lambda r: _write(
        r, "server/datafoundation/ai/x.py", "import zens_agent.tools\n"
    ),
    "R2 修改 sys.path": lambda r: _write(
        r, "server/tests/x.py", "import sys\nsys.path.insert(0, '../z')\n"
    ),
    "R2 前端越出 web/": lambda r: _write(
        r, "web/src/b.ts", "import x from '../../frontend/src/x';\n"
    ),
    "R2 前端导入主程序包": lambda r: _write(
        r, "web/src/c.ts", "import x from 'zens-frontend/lib';\n"
    ),
    "R3 子模块": lambda r: _write(r, ".gitmodules", '[submodule "z"]\n'),
    "R3 配置仓库外路径": lambda r: _write(
        r, "web/tsconfig.json", '{"include": ["../../elsewhere/src"]}'
    ),
    "R4 bridge 外构造客户端": lambda r: _write(
        r,
        "server/datafoundation/ai/c.py",
        "import httpx\nC = httpx.Client(base_url=settings.zens_url)\n",
    ),
    "R4 bridge 外主程序路径": lambda r: _write(
        r, "server/datafoundation/ai/p.py", 'P = "/api/v1/open/things"\n'
    ),
    "R4 内部路径": lambda r: _write(
        r, "server/datafoundation/bridge/paths.py", 'P = "/api/v1/internal/x"\n'
    ),
    "R4 常量不在允许清单": lambda r: _write(
        r, "server/datafoundation/bridge/paths.py", 'P = "/oauth/authorize/x"\n'
    ),
}


def _symlink_plant(root: Path) -> None:
    (root / "web").mkdir(exist_ok=True)
    (root / "web" / "outside").symlink_to("../../outside-of-repo")
    subprocess.run(["git", "add", "web/outside"], cwd=root, check=True)


def self_test() -> int:
    failed: list[str] = []
    with tempfile.TemporaryDirectory(prefix="df-sep-selftest-") as tmp:
        base = Path(tmp)
        clean = base / "clean"
        _clean_sample(clean)
        if check_all(clean):
            failed.append("干净样本有命中:" + "; ".join(f.render() for f in check_all(clean)))
        cases = dict(PLANTS)
        cases["R3 符号链接指向仓库外"] = _symlink_plant
        for index, (name, plant) in enumerate(cases.items()):
            repo = base / f"case{index}"
            _clean_sample(repo)
            plant(repo)
            rule = name.split()[0]
            if not any(f.rule == rule for f in check_all(repo)):
                failed.append(name)
        # R5:两个仓库植入同一段 9 行逻辑(注释与空白不同),必须被抓到,且输出不含代码原文。
        zens = base / "zens"
        _git_init(zens)
        code_line = "value_5 = compute(5) + offset_5"
        copied = (
            "# 不同的注释\n"
            + "\n".join(f"   value_{i}  =  compute({i}) + offset_{i}   # x" for i in range(3, 12))
            + "\n"
        )
        _write(zens, "backend/calc.py", copied)
        _write(zens, "testdata/ext/MANIFEST.sha256", "x\n")
        _write(
            zens,
            "testdata/ext/same.py",
            (clean / "server/datafoundation/engine/calc.py").read_text("utf-8"),
        )
        hits = check_copy(clean, zens)
        rendered = "\n".join(f.render() for f in hits)
        if not any(f.rule == "R5" and "backend/calc.py" in f.message for f in hits):
            failed.append("R5 复制片段")
        if code_line in rendered or "compute(" in rendered:
            failed.append("R5 输出含代码原文")
        if "testdata/ext/same.py" in rendered:
            failed.append("R5 未排除带 MANIFEST 的协议样例副本")
        other = base / "zens-clean"
        _git_init(other)
        _write(other, "backend/main.go", "package main\n\nfunc main() {\n}\n")
        if check_copy(clean, other):
            failed.append("R5 干净样本有命中")
    if failed:
        print("check_separation 自测失败:" + "、".join(failed))
        return 1
    print(
        f"check_separation 自测通过({len(PLANTS) + 1} 个 R1–R4 植入、"
        "R5 复制与不泄露原文、干净样本零命中)"
    )
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="数据基座侧分离守卫(16 §3.5)")
    parser.add_argument("mode", nargs="?", choices=("all", "copy"))
    parser.add_argument("--zens-dir", type=Path)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.self_test:
            return self_test()
        if args.mode == "all":
            return emit(check_all(ROOT), args.json, "all")
        if args.mode == "copy":
            if args.zens_dir is None:
                raise UsageError("copy 必须给 --zens-dir(16 §3.5:闸门模式下按不通过处理)")
            return emit(check_copy(ROOT, args.zens_dir.resolve()), args.json, "copy")
        raise UsageError("需要子命令 all 或 copy,或 --self-test")
    except UsageError as exc:
        print(f"check_separation:{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
