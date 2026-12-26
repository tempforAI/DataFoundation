#!/usr/bin/env python3
"""环境变量四处一致检查(14 §3.1 第 2 条、§3.5;16 §5.4 D6、SEP-3.8)。只用标准库,从不输出变量值。

本包(P1-02)落地的部分
  检查 1 总表(14 §3.2)变量名唯一、匹配 ^DF_[A-Z0-9_]+$、出处非空;统计行的总数与按出处分册的个数
         与表行一致。
  检查 2 deploy/.env.example 与 `scripts/init-env.sh --example` 输出逐字节一致(两者都在时)。
  检查 3 总表里应进 .env 的变量都出现在 .env.example;.env.example 里的 DF_* 都在总表;无 DF_TEST_*。
  检查 5 server/datafoundation/config.py(语法树读,不导入)的变量名集合 = 总表容器列含 S/W/T 的集合。
  检查 8 deploy/ 下编排文件、.env.example、Caddyfile 无疑似密钥字面值。
  D6    正式编排(deploy/docker-compose*.yml,测试依赖编排除外)不出现 DF_TEST_*、JOINT_*、ZENS_*。
  SEP-2.1 .env.example 没有 ZENS_DATABASE_URL、POSTGRES_*、指向主程序 postgres 服务的连接串
        (编排里 POSTGRES_* 只进 df-postgres 由 check_deploy_separation.py 按渲染结果核对)。
分期约定【假设,见 docs/progress/P1-02.md】
  .env.example、init-env.sh 由 P1-19 落地,config.py 由 P1-03 落地;
  文件不存在时该项打印「待落地」不判失败。
  检查 4、6、7 要按组合渲染 `docker compose config`,随正式编排(P1-19)一起实现:正式编排一旦存在而这
  三项仍未实现,本脚本判失败,防止「文件有了、检查没跟上」静默通过。
config.py 的约定:设置模型里每个变量名以完整字面量出现(如 Field(alias="DF_TIER")),或模型
  model_config 写 env_prefix="DF_" 时取「DF_ + 字段名大写」。两种写法都能被语法树读出。
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC_GLOB = "docs/14-*.md"
NAME_RE = re.compile(r"^DF_[A-Z0-9_]+$")
ENV_EXAMPLE = "deploy/.env.example"
INIT_ENV = "scripts/init-env.sh"
CONFIG_PY = "server/datafoundation/config.py"
FORMAL_COMPOSE_GLOB = "deploy/docker-compose*.yml"
TEST_COMPOSE = "deploy/docker-compose.test-deps.yml"
SECRET_FILES = (
    "deploy/docker-compose*.yml",
    "deploy/.env.example",
    "deploy/Caddyfile*",
)
APP_CONTAINERS = {"S", "W", "T"}
# compose 解析期使用、改名映射、只进其它容器的变量不进应用设置模型;F、I 两类按 §3.5 检查 5 算进去。
FORBIDDEN_IN_FORMAL = re.compile(r"\b(DF_TEST_[A-Z0-9_]*|JOINT_[A-Z0-9_]*|ZENS_[A-Z0-9_]*)\b")
SECRET_PATTERNS = (
    ("私钥头", re.compile("-----BEGIN" + r"[A-Z ]*PRIVATE KEY")),
    ("配对码", re.compile(r"\bzp1_[a-z2-7]{32}\b")),
    ("长十六进制串", re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{32,}(?![0-9a-fA-F])")),
    (
        "长 Base64 串",
        re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{32,}={0,2}(?![A-Za-z0-9+/=])"),
    ),
)
# 16:SEP-2.1:指向主程序 compose 服务名 postgres 的连接串。
MAIN_DB_HOST = re.compile(r"(@|//)postgres(:|/|\s|$)")
# 镜像摘要(@sha256:…)是公开的固定值,不是密钥。
DIGEST_CONTEXT = re.compile(r"sha256:[0-9a-f]{64}")


@dataclass(frozen=True)
class Var:
    name: str
    containers: frozenset[str]
    origin: str
    default: str
    line: int


def parse_table(doc: Path) -> tuple[list[Var], str]:
    """解析 14 §3.2:返回变量行与统计段落文字。"""
    text = doc.read_text(encoding="utf-8")
    start = text.index("### 3.2 总表")
    end = text.index("### 3.3", start)
    section = text[start:end]
    base_line = text.count("\n", 0, start) + 1
    rows: list[Var] = []
    for offset, line in enumerate(section.splitlines()):
        cells = (
            [c.strip() for c in line.strip().strip("|").split("|")] if line.startswith("|") else []
        )
        if not cells or not cells[0].startswith("`DF_"):
            continue
        name = cells[0].split("`")[1]
        containers = (
            frozenset(re.findall(r"\b([SWTPKRCIF])\b", cells[-2]))
            if len(cells) >= 7
            else frozenset()
        )
        origin = cells[-1] if len(cells) >= 7 else ""
        default = cells[2] if len(cells) >= 7 else ""
        rows.append(Var(name, containers, origin, default, base_line + offset))
    stats = next((p for p in section.split("\n\n") if p.startswith("**统计**")), "")
    return rows, stats


def origin_book(origin: str) -> str:
    match = re.search(r"\d{2}", origin)
    return match.group(0) if match else ""


def check_table(rows: list[Var], stats: str, problems: list[str]) -> None:
    duplicates = [n for n, c in Counter(v.name for v in rows).items() if c > 1]
    for name in duplicates:
        problems.append(f"检查 1 变量名重复:{name}")
    for var in rows:
        if not NAME_RE.match(var.name):
            problems.append(f"检查 1 第 {var.line} 行变量名不合规:{var.name}")
        if not var.origin or not origin_book(var.origin):
            problems.append(f"检查 1 第 {var.line} 行 {var.name} 出处为空或读不出分册")
        if not var.containers:
            problems.append(f"检查 1 第 {var.line} 行 {var.name} 容器列为空")
    total = re.search(r"总表共\s*(\d+)\s*个", stats)
    if not total:
        problems.append("检查 1 找不到统计行「总表共 N 个」")
    elif int(total.group(1)) != len(rows):
        problems.append(f"检查 1 统计行写 {total.group(1)} 个,表里实际 {len(rows)} 行")
    counted = Counter(origin_book(v.origin) for v in rows)
    for book, number in re.findall(r"(\d{2}) 定义 (\d+) 个", stats):
        if counted.get(book, 0) != int(number):
            problems.append(
                f"检查 1 统计行写出处 {book} 定义 {number} 个,表里实际 {counted.get(book, 0)} 个"
            )
    own = re.search(r"本文新定 (\d+) 个", stats)
    if own and counted.get("14", 0) != int(own.group(1)):
        problems.append(
            f"检查 1 统计行写本文新定 {own.group(1)} 个,表里实际 {counted.get('14', 0)} 个"
        )


def env_example_names(path: Path) -> list[str]:
    names = []
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\s*#?\s*([A-Z][A-Z0-9_]*)\s*=", line)
        if match:
            names.append(match.group(1))
    return names


def check_env_example(root: Path, rows: list[Var], problems: list[str], notes: list[str]) -> None:
    example = root / ENV_EXAMPLE
    init_env = root / INIT_ENV
    if not example.exists():
        notes.append(f"检查 2、3 待落地:{ENV_EXAMPLE} 尚未建立(P1-19)")
        if init_env.exists():
            problems.append(f"检查 2 {INIT_ENV} 已存在但 {ENV_EXAMPLE} 缺失")
        return
    if init_env.exists():
        rendered = subprocess.run(
            ["bash", str(init_env), "--example"],
            cwd=root,
            capture_output=True,
            check=False,
        )
        if rendered.returncode != 0 or rendered.stdout != example.read_bytes():
            problems.append(f"检查 2 {ENV_EXAMPLE} 与 init-env.sh --example 输出不一致")
    else:
        problems.append(f"检查 2 {ENV_EXAMPLE} 已存在但 {INIT_ENV} 缺失")
    names = env_example_names(example)
    for number, line in enumerate(example.read_text(encoding="utf-8").splitlines(), start=1):
        if re.search(r"\b(ZENS_DATABASE_URL|POSTGRES_[A-Z_]+)\b", line) or MAIN_DB_HOST.search(
            line
        ):
            problems.append(
                f"SEP-2.1 {ENV_EXAMPLE}:{number} 出现主程序库变量或指向主程序 postgres 的连接串"
            )
    table = {v.name for v in rows}
    expected = {
        v.name for v in rows if not v.containers & {"I", "F"} and "由 compose 映射" not in v.default
    }
    for name in sorted(set(names)):
        if name.startswith("DF_TEST_"):
            problems.append(f"检查 3 {ENV_EXAMPLE} 出现测试专用变量 {name}(SEP-3.8)")
        elif name.startswith("DF_") and name not in table:
            problems.append(f"检查 3 {ENV_EXAMPLE} 的 {name} 不在 14 §3.2 总表")
    for name in sorted(expected - set(names)):
        problems.append(f"检查 3 总表变量 {name} 未出现在 {ENV_EXAMPLE}")


def config_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and NAME_RE.match(node.value)
    }
    for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
        prefixed = any(
            isinstance(n, ast.keyword)
            and n.arg == "env_prefix"
            and isinstance(n.value, ast.Constant)
            and n.value.value == "DF_"
            for n in ast.walk(cls)
        )
        if not prefixed:
            continue
        for stmt in cls.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                field = stmt.target.id
                if field != "model_config":
                    names.add("DF_" + field.upper())
    return names


def check_config(root: Path, rows: list[Var], problems: list[str], notes: list[str]) -> None:
    path = root / CONFIG_PY
    if not path.exists():
        notes.append(f"检查 5 待落地:{CONFIG_PY} 尚未建立(P1-03)")
        return
    found = config_names(path)
    expected = {v.name for v in rows if v.containers & APP_CONTAINERS}
    for name in sorted(expected - found):
        problems.append(f"检查 5 设置模型缺总表变量 {name}")
    for name in sorted(found - expected):
        problems.append(f"检查 5 设置模型多出总表之外(或不进 S/W/T)的变量 {name}")


def check_compose(root: Path, problems: list[str], notes: list[str]) -> None:
    formal = [
        p
        for p in sorted(root.glob(FORMAL_COMPOSE_GLOB))
        if p.relative_to(root).as_posix() != TEST_COMPOSE
    ]
    if not formal:
        notes.append("检查 4、6、7 待落地:正式编排 deploy/docker-compose.yml 尚未建立(P1-19)")
        return
    for path in formal:
        rel = path.relative_to(root).as_posix()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            for match in FORBIDDEN_IN_FORMAL.finditer(line):
                problems.append(f"D6 {rel}:{number} 正式编排出现 {match.group(1)}")
    # Stop at real static rendering failure rather than accepting a hand-expanded YAML.
    from check_deploy_separation import UsageError, placeholder_env, render

    docs = sorted(root.glob(DOC_GLOB))
    if len(docs) != 1 or not (root / ENV_EXAMPLE).exists():
        problems.append("检查 4 缺少环境变量总表或示例")
        return
    rows, _ = parse_table(docs[0])
    roles = {
        "df-init": None,
        "df-server": "S",
        "df-worker": "W",
        "df-tools": "T",
        "df-postgres": "P",
        "df-caddy": "K",
        "df-relay": "R",
    }
    env = placeholder_env(root / ENV_EXAMPLE)
    env.update(
        COMPOSE_PROFILES="pg,worker,tools",
        DF_DB_URL="",
        DF_DB_ADMIN_URL="",
        DF_LOG_SYSLOG_ADDRESS="tcp+tls://logs.invalid:6514",
        DF_TRUST_PROXY="false",
    )
    base = ["deploy/docker-compose.yml"]
    combos = [(base, env)]
    for suffix in ("https", "datadisk", "logship"):
        overlay = f"deploy/docker-compose.{suffix}.yml"
        if (root / overlay).exists():
            combos.append((base + [overlay], env))
    # Phase four overlay is not a deliverable before its commands exist.
    relay_overlay = "deploy/docker-compose.tier3.yml"
    if (root / relay_overlay).exists():
        combos.append((base + [relay_overlay], env | {"DF_TIER": "3"}))
    combos.extend(
        [
            (
                base,
                env
                | {
                    "COMPOSE_PROFILES": "worker",
                    "DF_DB_URL": "postgresql://df_app:placeholder@df-db.invalid:5432/df",
                    "DF_DB_ADMIN_URL": "postgresql://df_owner:placeholder@df-db.invalid:5432/df",
                },
            ),
            (
                base,
                env
                | {
                    "COMPOSE_PROFILES": "pg",
                    "DF_TIER": "1",
                    "DF_JOBS_EMBEDDED": "true",
                },
            ),
        ]
    )
    for files, values in combos:
        try:
            cfg = render(root, files, values)
        except (UsageError, ValueError):
            problems.append("检查 4 真 Compose 渲染失败:" + " + ".join(files))
            continue
        services = cfg.get("services", {})
        if not isinstance(services, dict) or "df-server" not in services:
            problems.append("检查 4 缺少正式服务")
            continue
        for service, spec in services.items():
            if service not in roles or not isinstance(spec, dict):
                problems.append(f"检查 4 未登记服务:{service}")
                continue
            role = roles[service]
            present = set((spec.get("environment") or {}).keys())
            allowed = {
                v.name for v in rows if role and role in v.containers and "I" not in v.containers
            }
            if service == "df-postgres":
                allowed |= {"POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"}
            if relay_overlay not in files:
                allowed -= {
                    "DF_RELAY_PUBLIC_URL",
                    "DF_RELAY_INTERNAL_KEY",
                    "DF_RELAY_DIAL_ADDR",
                }
            for name in sorted(present - allowed):
                problems.append(f"检查 4 {service} 多出环境变量:{name}")
            for name in sorted(allowed - present):
                problems.append(f"检查 4 {service} 缺少环境变量:{name}")
            mounts = {m.get("target"): m for m in spec.get("volumes", []) if isinstance(m, dict)}
            if service in {"df-server", "df-tools", "df-worker"}:
                for target in ("/data/lake", "/data/files"):
                    mount = mounts.get(target)
                    if mount is None or bool(mount.get("read_only", False)) != (
                        service != "df-worker"
                    ):
                        problems.append(f"检查 6 {service} 挂载权限不合规:{target}")
            if ("/data/tmp/worker" in mounts) != (service == "df-worker"):
                problems.append(f"检查 6 {service} tmp/worker 挂载不合规")
            if service == "df-postgres" and spec.get("ports"):
                problems.append("检查 6 df-postgres 不得发布端口")
            if not spec.get("mem_limit") or not spec.get("cpus"):
                problems.append(f"检查 6 {service} 缺资源上限")
            if service == "df-server" and any(f.endswith(".https.yml") for f in files):
                if (
                    spec.get("ports")
                    or str((spec.get("environment") or {}).get("DF_TRUST_PROXY")).lower() != "true"
                ):
                    problems.append("检查 7 HTTPS 覆盖不合规")
            if service == "df-server" and not any(f.endswith(".https.yml") for f in files):
                if str((spec.get("environment") or {}).get("DF_TRUST_PROXY")).lower() == "true":
                    problems.append("检查 7 基础组合不应写死信任代理")
            if service in {"df-server", "df-worker", "df-tools"} and any(
                f.endswith(".logship.yml") for f in files
            ):
                logging = spec.get("logging") or {}
                address = str((logging.get("options") or {}).get("syslog-address", ""))
                if logging.get("driver") != "syslog" or not address.startswith("tcp+tls://"):
                    problems.append(f"检查 7 {service} 日志 TLS 配置不合规")
    notes.append(f"检查 4、6、7:真 Compose config 渲染 {len(combos)} 个组合（非容器运行）")


def check_secrets(root: Path, problems: list[str]) -> int:
    scanned = 0
    for pattern in SECRET_FILES:
        for path in sorted(root.glob(pattern)):
            scanned += 1
            rel = path.relative_to(root).as_posix()
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                cleaned = DIGEST_CONTEXT.sub("", line)
                for label, regex in SECRET_PATTERNS:
                    if regex.search(cleaned):
                        problems.append(f"检查 8 {rel}:{number} 疑似密钥字面值({label})")
    return scanned


def run(root: Path) -> int:
    problems: list[str] = []
    notes: list[str] = []
    docs = sorted(root.glob(DOC_GLOB))
    if len(docs) != 1:
        print(f"check_env:找不到唯一的 {DOC_GLOB}", file=sys.stderr)
        return 2
    rows, stats = parse_table(docs[0])
    check_table(rows, stats, problems)
    check_env_example(root, rows, problems, notes)
    check_config(root, rows, problems, notes)
    check_compose(root, problems, notes)
    scanned = check_secrets(root, problems)
    print(f"  检查 1 总表 {len(rows)} 个 DF_* 变量")
    print(f"  检查 8 扫描部署文件 {scanned} 个")
    for note in notes:
        print(f"  {note}")
    if problems:
        print("环境变量检查失败:")
        for line in problems:
            print(f"  - {line}")
        return 1
    print("环境变量检查通过。")
    return 0


def _sample(
    root: Path, *, stated: int = 3, duplicate: bool = False, bad_name: bool = False
) -> None:
    rows = [
        "| `DF_TIER` | 是 | — | 1/2 | 档位 | S、W、T | 02 §3 |",
        "| `DF_HTTP_PORT` | 否 | `8700` | 端口 | 宿主端口 | C | 14 |",
        "| `DF_bad` | 否 | — | — | — | S | 14 |"
        if bad_name
        else "| `DF_LOG_LEVEL` | 否 | INFO | — | 级别 | S、W | 14 |",
    ]
    if duplicate:
        rows.append(rows[0])
    stats = f"**统计**:总表共 {stated} 个 `DF_*` 变量。按出处:02 定义 1 个、本文新定 2 个。"
    doc = "# x\n\n### 3.2 总表\n\n| 变量 | 必填 | 缺省 | 取值 | 作用 | 容器 | 出处 |\n"
    doc += "|---|---|---|---|---|---|---|\n"
    doc += "\n".join(rows) + "\n\n" + stats + "\n\n### 3.3 下一节\n"
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "docs" / "14-部署.md").write_text(doc, encoding="utf-8")


def self_test() -> int:
    import contextlib
    import io

    def run_case(build: object) -> int:
        with tempfile.TemporaryDirectory(prefix="df-env-selftest-") as tmp:
            root = Path(tmp)
            build(root)  # type: ignore[operator]
            with contextlib.redirect_stdout(io.StringIO()):
                return run(root)

    def with_config(extra: str) -> object:
        def build(root: Path) -> None:
            _sample(root)
            (root / "server/datafoundation").mkdir(parents=True)
            (root / CONFIG_PY).write_text(
                'class Settings:\n    model_config = dict(env_prefix="DF_")\n    tier: int\n'
                f"    log_level: str\n{extra}",
                encoding="utf-8",
            )

        return build

    def with_file(rel: str, text: str) -> object:
        def build(root: Path) -> None:
            _sample(root)
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(text, encoding="utf-8")

        return build

    key_line = "KEY=" + "ab12" * 12 + "\n"
    cases = {
        "干净样本通过": (_sample, 0),
        "统计数与表行不符判失败": (lambda r: _sample(r, stated=4), 1),
        "变量名重复判失败": (lambda r: _sample(r, duplicate=True), 1),
        "变量名不合规判失败": (lambda r: _sample(r, bad_name=True), 1),
        "设置模型与总表一致通过": (with_config(""), 0),
        "设置模型多出变量判失败": (with_config("    extra_knob: int\n"), 1),
        ".env.example 出现 DF_TEST_* 判失败": (
            with_file(ENV_EXAMPLE, "DF_TEST_X=1\n"),
            1,
        ),
        ".env.example 指向主程序库判失败(SEP-2.1)": (
            with_file(ENV_EXAMPLE, "DF_DB_URL=postgresql://u@postgres:5432/zens\n"),
            1,
        ),
        "正式编排出现 ZENS_* 判失败": (
            with_file("deploy/docker-compose.yml", "x: ${ZENS_URL}\n"),
            1,
        ),
        "部署文件疑似密钥判失败": (
            with_file("deploy/docker-compose.test-deps.yml", key_line),
            1,
        ),
    }
    failed = [name for name, (build, expected) in cases.items() if run_case(build) != expected]
    if failed:
        print("check_env 自测失败:" + "、".join(failed))
        return 1
    print(f"check_env 自测通过({len(cases)} 项)")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="环境变量四处一致检查(14 §3.5)")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    return self_test() if args.self_test else run(ROOT)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
