#!/usr/bin/env python3
"""数据基座侧部署分离检查(16 §5.4;SEP-3.4、3.5、3.8、5.1、2.1)。

标准库 + 本机 docker compose。

规则(作用于 `docker compose config --format json` 渲染后的结果)
  D1 顶层 name 固定为 datafoundation【16 假设 A2】,且不是 zens
  D2 网络:没有 external 网络、network_mode 不是 host / container:
  D3 卷与挂载:没有 external 卷、没有 volumes_from;绑定挂载不越出 deploy/ 与数据盘目录
  D4 端口:df-postgres 不发布端口;发布的宿主端口不等于主程序缺省 8080
  D5 每个服务都设了内存与 CPU 上限
  D6 df-server、df-worker 无 ZENS_*;正式组合无 DF_TEST_*、JOINT_*
  D7 Dockerfile 的 FROM 与服务 image 只引用允许清单里的公共基础镜像(或本仓库构建的镜像)
  D8(给了 --zens-dir,期闸门)两边网络名、卷名、宿主端口集合不相交
组合
  正式编排(P1-19 落地):deploy/docker-compose.yml 单独,及叠加每个覆盖文件;变量从 deploy/.env.example
  派生、占位值填充(不含真实密钥)。正式编排尚未建立时打印「待落地」。
  测试依赖编排 deploy/docker-compose.test-deps.yml 按「测试组合」核对 D2、D3、D5 与「端口只绑回环」,
  它本来就带 DF_TEST_*,不按 D1、D6 判。
输出只有「规则 服务 字段 说明」,不输出变量值。退出码 0 / 1 / 2。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ALLOW_FILE = "scripts/separation-allow.json"
BASE = "deploy/docker-compose.yml"
TEST_DEPS = "deploy/docker-compose.test-deps.yml"
# 与主程序 tests/deploy/check_compose_env.py 的五种叠加一致(16 §5.4)。
ZENS_SINGLE = "deploy/docker-compose.single.yml"
ZENS_HTTPS = "deploy/docker-compose.https.yml"
ZENS_TEST = "deploy/docker-compose.test.yml"
ZENS_COMBINATIONS = (
    (BASE,),
    (BASE, ZENS_SINGLE),
    (BASE, ZENS_HTTPS),
    (BASE, ZENS_SINGLE, ZENS_HTTPS),
    (BASE, ZENS_TEST),
)
# 不属于正式组合的覆盖文件:测试依赖、联调与测试覆盖(SEP-3.8 只允许 DF_TEST_* 出现在这些里)。
NON_FORMAL = re.compile(r"docker-compose\.(test|joint)[^/]*\.yml$")
APP_SERVICES = {"df-server", "df-worker"}


@dataclass
class Finding:
    rule: str
    service: str
    field: str
    message: str

    def render(self) -> str:
        return f"{self.rule} {self.service} {self.field} {self.message}"


class UsageError(Exception):
    pass


def load_allow(root: Path) -> dict[str, object]:
    allow: dict[str, object] = json.loads((root / ALLOW_FILE).read_text(encoding="utf-8"))
    licenses = root / "scripts" / "license-exceptions.json"
    if licenses.exists():
        images = json.loads(licenses.read_text(encoding="utf-8")).get("test_images", [])
        allow["test_image_allow"] = [str(entry["image"]) for entry in images]
    return allow


def _env_names(service: dict[str, object]) -> list[str]:
    env = service.get("environment") or {}
    if isinstance(env, list):
        return [str(item).split("=", 1)[0] for item in env]
    return list(env)  # type: ignore[arg-type]


def _image_allowed(image: str, allow: list[str]) -> bool:
    return any(
        image == a
        or image.startswith(a + "@")
        or image.startswith(a + "-")
        or image.startswith(a + ".")
        for a in allow
    )


def _positive_limit(value: object, *, memory: bool = False) -> bool:
    """只认有限、正的限额。compose 渲染内存可能为字节数或带单位的字符串。"""
    if value is None or isinstance(value, bool):
        return False
    raw = str(value).strip()
    if memory:
        match = re.fullmatch(r"(\d+(?:\.\d+)?)(?:[kmgtp]i?b?|b)?", raw, re.IGNORECASE)
        if match is None:
            return False
        raw = match.group(1)
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        return False
    return amount.is_finite() and amount > 0


def _resource_limits(service: dict[str, object]) -> dict[str, object]:
    """部署资源的 reservations 是保留量,不是 limits;两个字段各自独立判定。"""
    deploy = service.get("deploy")
    resources = deploy.get("resources") if isinstance(deploy, dict) else None
    limits = resources.get("limits") if isinstance(resources, dict) else None
    return limits if isinstance(limits, dict) else {}


def check_rendered(
    config: dict[str, object],
    allow: dict[str, object],
    *,
    formal: bool,
    bind_roots: list[Path],
) -> list[Finding]:
    findings: list[Finding] = []
    services: dict[str, dict[str, object]] = config.get("services", {})  # type: ignore[assignment]
    # 测试组合的镜像必须登记在许可证例外清单的 test_images 里(17 §2.1),且按摘要固定。
    key = "image_allow" if formal else "test_image_allow"
    image_allow = [str(x) for x in allow.get(key, [])]  # type: ignore[union-attr]
    zens_port = int(allow.get("zens_default_port", 8080))  # type: ignore[call-overload]
    if formal:
        name = str(config.get("name", ""))
        if name != allow.get("project_name") or name.lower() == "zens":
            findings.append(
                Finding("D1", "-", "name", f"项目名应固定为 {allow.get('project_name')}")
            )
    for net_name, net in (config.get("networks") or {}).items():  # type: ignore[union-attr]
        if isinstance(net, dict) and net.get("external"):
            findings.append(Finding("D2", "-", f"networks.{net_name}", "使用 external 网络"))
    for vol_name, vol in (config.get("volumes") or {}).items():  # type: ignore[union-attr]
        if isinstance(vol, dict) and vol.get("external"):
            findings.append(Finding("D3", "-", f"volumes.{vol_name}", "使用 external 卷"))
    for svc_name, svc in sorted(services.items()):
        mode = str(svc.get("network_mode", ""))
        if mode == "host" or mode.startswith(("container:", "service:")):
            findings.append(Finding("D2", svc_name, "network_mode", f"不允许 {mode.split(':')[0]}"))
        if svc.get("volumes_from"):
            findings.append(Finding("D3", svc_name, "volumes_from", "不允许 volumes_from"))
        for mount in svc.get("volumes") or []:  # type: ignore[union-attr]
            if isinstance(mount, dict) and mount.get("type") == "bind":
                source = Path(str(mount.get("source", ""))).resolve()
                if not any(source == r or r in source.parents for r in bind_roots):
                    findings.append(Finding("D3", svc_name, "volumes", "绑定挂载越出允许目录"))
        for port in svc.get("ports") or []:  # type: ignore[union-attr]
            published = str(port.get("published", "")) if isinstance(port, dict) else ""
            host_ip = str(port.get("host_ip", "")) if isinstance(port, dict) else ""
            if formal and svc_name == "df-postgres":
                findings.append(Finding("D4", svc_name, "ports", "df-postgres 不得发布端口"))
            if published == str(zens_port):
                findings.append(
                    Finding(
                        "D4",
                        svc_name,
                        "ports",
                        f"宿主端口与主程序缺省 {zens_port} 相同",
                    )
                )
            if not formal and host_ip != "127.0.0.1":
                findings.append(Finding("D4", svc_name, "ports", "测试依赖端口必须只绑本机回环"))
        limits = _resource_limits(svc)
        if not any(
            _positive_limit(value, memory=True)
            for value in (svc.get("mem_limit"), limits.get("memory"))
        ):
            findings.append(Finding("D5", svc_name, "mem_limit", "未设置有效内存上限"))
        if not any(_positive_limit(value) for value in (svc.get("cpus"), limits.get("cpus"))):
            findings.append(Finding("D5", svc_name, "cpus", "未设置有效 CPU 上限"))
        names = _env_names(svc)
        if formal:
            findings += _main_db_refs(svc_name, svc)
            for var in names:
                if var.startswith(("DF_TEST_", "JOINT_")):
                    findings.append(Finding("D6", svc_name, "environment", f"正式组合出现 {var}"))
                if svc_name in APP_SERVICES and var.startswith("ZENS_"):
                    findings.append(Finding("D6", svc_name, "environment", f"出现主程序变量 {var}"))
        image = str(svc.get("image", ""))
        if image and not formal and "@sha256:" not in image:
            findings.append(Finding("D7", svc_name, "image", "测试镜像未按摘要固定"))
        if image and not svc.get("build") and not _image_allowed(image, image_allow):
            if (
                not image.startswith(("datafoundation/", "df-"))
                and not re.fullmatch(
                    r"datafoundation:[0-9]+(?:\.[0-9]+){2}(?:[-.][A-Za-z0-9.-]+)?",
                    image,
                )
            ) or "zens" in image.lower():
                findings.append(Finding("D7", svc_name, "image", "镜像不在允许清单"))
    return findings


MAIN_DB_HOST = re.compile(r"(@|//)postgres(:|/|$)")


def _main_db_refs(svc_name: str, svc: dict[str, object]) -> list[Finding]:
    """16:SEP-2.1:配置面没有主库地址(只报服务与变量名,不报值)。"""
    found = []
    env = svc.get("environment") or {}
    if isinstance(env, list):
        pairs = [(str(i).split("=", 1) + [""])[:2] for i in env]
    else:
        pairs = [[str(k), str(v or "")] for k, v in env.items()]  # type: ignore[union-attr]
    for name, value in pairs:
        if name == "ZENS_DATABASE_URL":
            found.append(
                Finding("D6", svc_name, "environment", "出现主程序库变量 ZENS_DATABASE_URL")
            )
        if name.startswith("POSTGRES_") and svc_name != "df-postgres":
            found.append(Finding("D6", svc_name, "environment", f"{name} 只能进 df-postgres"))
        if MAIN_DB_HOST.search(value):
            found.append(
                Finding("D6", svc_name, "environment", f"{name} 指向主程序服务名 postgres")
            )
    return found


def check_dockerfiles(root: Path, allow: dict[str, object]) -> tuple[list[Finding], int]:
    image_allow = [str(x) for x in allow.get("image_allow", [])]  # type: ignore[union-attr]
    findings: list[Finding] = []
    files = [
        p
        for p in root.rglob("Dockerfile*")
        if not any(part in (".venv", "node_modules", ".git") for part in p.parts)
    ]
    for path in sorted(files):
        stages: set[str] = set()
        for line in path.read_text(encoding="utf-8").splitlines():
            match = re.match(
                r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?",
                line,
                re.IGNORECASE,
            )
            if not match:
                continue
            image = match.group(1)
            if image not in stages and not _image_allowed(image, image_allow):
                findings.append(
                    Finding(
                        "D7",
                        path.relative_to(root).as_posix(),
                        "FROM",
                        "基础镜像不在允许清单",
                    )
                )
            if match.group(2):
                stages.add(match.group(2))
    return findings, len(files)


def render(root: Path, files: list[str], env: dict[str, str]) -> dict[str, object]:
    docker = shutil.which("docker")
    if docker is None:
        raise UsageError("需要本机 docker compose")
    with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False, encoding="utf-8") as handle:
        handle.write("".join(f"{k}={v}\n" for k, v in env.items()))
        env_file = handle.name
    try:
        args = [docker, "compose", "--env-file", env_file]
        for rel in files:
            args += ["-f", str(root / rel)]
        done = subprocess.run(
            args + ["config", "--format", "json"],
            capture_output=True,
            check=False,
            cwd=root,
            env={
                "PATH": "/usr/bin:/bin:/usr/local/bin",
                **(
                    {"DOCKER_CONFIG": os.environ["DOCKER_CONFIG"]}
                    if "DOCKER_CONFIG" in os.environ
                    else {}
                ),
            },
        )
    finally:
        Path(env_file).unlink()
    if done.returncode != 0:
        # 只回报失败,不回显渲染错误全文(可能含变量值)。
        raise UsageError(f"docker compose config 渲染失败:{' + '.join(files)}")
    return json.loads(done.stdout)


def placeholder_env(example: Path) -> dict[str, str]:
    env = {}
    for line in example.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\s*#?\s*(DF_[A-Z0-9_]+)\s*=\s*(.*)$", line)
        if match:
            env[match.group(1)] = match.group(2).strip() or "placeholder"
    return env


REQUIRED_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):?\?")


def required_placeholders(compose: Path) -> dict[str, str]:
    """编排文件里写成 ${X:?…} 或 ${X?…} 的必填变量 → 占位值(D8 渲染用,不读任何真实值)。"""
    names = REQUIRED_VAR.findall(compose.read_text(encoding="utf-8"))
    return {name: "placeholder" for name in sorted(set(names))}


def formal_combinations(root: Path) -> list[list[str]]:
    if not (root / BASE).exists():
        return []
    overrides = sorted(
        p.relative_to(root).as_posix()
        for p in (root / "deploy").glob("docker-compose.*.yml")
        if not NON_FORMAL.search(p.name)
    )
    return [[BASE]] + [[BASE, o] for o in overrides]


def run(root: Path, zens_dir: Path | None, as_json: bool) -> int:
    allow = load_allow(root)
    findings: list[Finding] = []
    notes: list[str] = []
    rendered: list[dict[str, object]] = []
    combos = formal_combinations(root)
    if combos:
        example = root / "deploy" / ".env.example"
        if not example.exists():
            raise UsageError("正式编排存在但缺 deploy/.env.example,无法派生渲染变量")
        env = placeholder_env(example)
        env["COMPOSE_PROFILES"] = "pg,worker,tools"
        bind_roots = [
            root / "deploy",
            root / "backups",
            root / "exports",
            Path("/data"),
        ]
        for combo in combos:
            config = render(root, combo, env)
            rendered.append(config)
            findings += check_rendered(config, allow, formal=True, bind_roots=bind_roots)
    else:
        if zens_dir is not None:
            raise UsageError("正式编排尚未建立(P1-19),不能验收 D8")
        notes.append(
            "正式编排 deploy/docker-compose.yml 尚未建立(P1-19);D1–D6 本次只跑测试组合与自测样例"
        )
    if (root / TEST_DEPS).exists():
        test_env = {
            "DF_TEST_DEPS_PROJECT": "df-testdeps-check",
            "DF_TEST_PG_PASSWORD": "placeholder",
            "DF_TEST_MYSQL_ROOT_PASSWORD": "placeholder",
            "DF_TEST_MYSQL_PASSWORD": "placeholder",
            "DF_TEST_MSSQL_PASSWORD": "placeholder",
        }
        config = render(root, [TEST_DEPS], test_env)
        findings += check_rendered(config, allow, formal=False, bind_roots=[root / "deploy"])
        notes.append(
            f"测试组合 {TEST_DEPS}:{len(config.get('services', {}))} 个服务"
            "已核对 D2、D3、D4(回环)、D5"
        )  # type: ignore[arg-type]
    docker_findings, dockerfiles = check_dockerfiles(root, allow)
    findings += docker_findings
    notes.append(
        f"D7 Dockerfile {dockerfiles} 个" + ("(镜像由 P1-19 落地)" if not dockerfiles else "")
    )
    if zens_dir is not None:
        findings += check_disjoint(rendered, zens_dir)
        notes.append(
            f"D8 已渲染主程序 {len(ZENS_COMBINATIONS)} 个编排,与本仓 {len(rendered)} 个正式组合"
            "比对网络、卷、端口"
        )
    if as_json:
        print(
            json.dumps(
                {"notes": notes, "violations": [f.__dict__ for f in findings]},
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        for note in notes:
            print(f"  {note}")
        for finding in findings:
            print(finding.render())
        print("check_deploy_separation:" + ("通过" if not findings else f"{len(findings)} 项违规"))
    return 1 if findings else 0


def _names(config: dict[str, object]) -> tuple[set[str], set[str], set[str]]:
    project = str(config.get("name", ""))
    nets = {
        str((n or {}).get("name") or f"{project}_{k}")
        for k, n in (config.get("networks") or {}).items()
    }  # type: ignore[union-attr]
    vols = {
        str((v or {}).get("name") or f"{project}_{k}")
        for k, v in (config.get("volumes") or {}).items()
    }  # type: ignore[union-attr]
    ports = {
        str(p.get("published"))
        for s in (config.get("services") or {}).values()  # type: ignore[union-attr]
        for p in s.get("ports") or []
        if isinstance(p, dict) and p.get("published")
    }
    return nets, vols, ports


def check_disjoint(ours: list[dict[str, object]], zens_dir: Path) -> list[Finding]:
    """D8(期闸门):与主程序编排的网络、卷、宿主端口不相交。主程序组合按其 deploy/ 下文件渲染。"""
    if not ours:
        raise UsageError("本仓无正式组合,不能验收 D8")
    findings = []
    for combo in ZENS_COMBINATIONS:
        # 所有覆盖文件也可能包含必填变量(例如 ZENS_DOMAIN);仅放占位值,不读真实密钥。
        env: dict[str, str] = {}
        for rel in combo:
            path = zens_dir / rel
            if not path.exists():
                raise UsageError(f"--zens-dir 下没有 {rel}")
            env.update(required_placeholders(path))
        theirs = render(zens_dir, list(combo), env)
        for config in ours:
            for hit in _disjoint_pair(config, theirs):
                findings.append(
                    Finding(
                        hit.rule,
                        hit.service,
                        hit.field,
                        f"与主程序组合 {' + '.join(combo)} 重名或冲突:{hit.message}",
                    )
                )
    return findings


SAMPLE = {
    "name": "datafoundation",
    "networks": {"default": {"name": "datafoundation_default"}},
    "volumes": {"df-data": {"name": "datafoundation_df-data"}},
    "services": {
        "df-server": {
            "image": "datafoundation/df:1",
            "environment": {"DF_TIER": "2"},
            "ports": [{"published": "8700", "target": 8700}],
            "mem_limit": "1g",
            "cpus": 2.0,
        },
        "df-postgres": {
            "image": "pgvector/pgvector:pg16",
            "mem_limit": "512m",
            "cpus": 1.0,
        },
    },
}


def self_test() -> int:
    import copy

    allow = load_allow(ROOT)
    roots = [Path("/data")]

    def mutate(fn: object) -> list[Finding]:
        config = copy.deepcopy(SAMPLE)
        fn(config)  # type: ignore[operator]
        return check_rendered(config, allow, formal=True, bind_roots=roots)

    cases = {
        "D1 项目名为 zens": ("D1", lambda c: c.update(name="zens")),
        "D2 external 网络": (
            "D2",
            lambda c: c["networks"].update(zens_net={"external": True}),
        ),
        "D2 host 网络": (
            "D2",
            lambda c: c["services"]["df-server"].update(network_mode="host"),
        ),
        "D3 external 卷": (
            "D3",
            lambda c: c["volumes"].update(zens_data={"external": True}),
        ),
        "D3 越出的绑定挂载": (
            "D3",
            lambda c: c["services"]["df-server"].update(
                volumes=[{"type": "bind", "source": "/srv/zens/data", "target": "/x"}]
            ),
        ),
        "D4 df-postgres 发布端口": (
            "D4",
            lambda c: c["services"]["df-postgres"].update(
                ports=[{"published": "5432", "target": 5432}]
            ),
        ),
        "D4 宿主端口 8080": (
            "D4",
            lambda c: c["services"]["df-server"].update(
                ports=[{"published": "8080", "target": 8700}]
            ),
        ),
        "D5 无内存上限": ("D5", lambda c: c["services"]["df-server"].pop("mem_limit")),
        "D6 ZENS_* 进应用容器": (
            "D6",
            lambda c: c["services"]["df-server"]["environment"].update(ZENS_URL="x"),
        ),
        "D6 DF_TEST_* 进正式组合": (
            "D6",
            lambda c: c["services"]["df-postgres"].update(environment={"DF_TEST_GATE": "1"}),
        ),
        "D6 主程序库连接串(SEP-2.1)": (
            "D6",
            lambda c: c["services"]["df-server"]["environment"].update(
                DF_DB_URL="postgresql://u@postgres:5432/zens"
            ),
        ),
        "D6 POSTGRES_* 进应用容器": (
            "D6",
            lambda c: c["services"]["df-server"]["environment"].update({"POSTGRES_USER": "x"}),
        ),
        "D7 引用主程序镜像": (
            "D7",
            lambda c: c["services"]["df-postgres"].update(image="zens/backend:1"),
        ),
    }
    failed = [
        name for name, (rule, fn) in cases.items() if not any(f.rule == rule for f in mutate(fn))
    ]
    if check_rendered(copy.deepcopy(SAMPLE), allow, formal=True, bind_roots=roots):
        failed.append("干净样本有命中")
    with tempfile.TemporaryDirectory(prefix="df-deploysep-selftest-") as tmp:
        (Path(tmp) / "Dockerfile").write_text(
            "FROM python:3.12-slim AS build\nFROM build\nFROM zens/agent:1\n",
            encoding="utf-8",
        )
        hits, _ = check_dockerfiles(Path(tmp), allow)
        if len(hits) != 1:
            failed.append("D7 Dockerfile FROM")
    test_cfg = {
        "services": {
            "src": {
                "image": "postgres:16-alpine",
                "mem_limit": "1g",
                "cpus": 1,
                # 植入的违规样例:端口绑全部网卡。
                "ports": [{"published": "5432", "host_ip": "0.0.0.0", "target": 5432}],  # noqa: S104
            }
        }
    }
    test_hits = {
        (f.rule, f.message) for f in check_rendered(test_cfg, allow, formal=False, bind_roots=roots)
    }
    if ("D4", "测试依赖端口必须只绑本机回环") not in test_hits:
        failed.append("测试组合端口未绑回环")
    if ("D7", "测试镜像未按摘要固定") not in test_hits:
        failed.append("测试镜像未按摘要固定")
    a = copy.deepcopy(SAMPLE)
    if not any(f.rule == "D8" for f in _disjoint_pair(a, copy.deepcopy(SAMPLE))):
        failed.append("D8 重名")
    if not _placeholders_ok():
        failed.append("D8 必填变量占位")
    failed.extend(_resource_limits_self_test(allow, roots))
    failed.extend(_disjoint_combinations_self_test())
    if failed:
        print("check_deploy_separation 自测失败:" + "、".join(failed))
        return 1
    print(f"check_deploy_separation 自测通过({len(cases) + 13} 项)")
    return 0


def _resource_limits_self_test(allow: dict[str, object], roots: list[Path]) -> list[str]:
    import copy

    cases = (
        (
            "仅保留量",
            {"reservations": {"memory": "64m", "cpus": "1"}},
            {"mem_limit", "cpus"},
        ),
        ("仅 CPU 上限", {"limits": {"cpus": "1"}}, {"mem_limit"}),
        ("仅内存上限", {"limits": {"memory": "64m"}}, {"cpus"}),
        ("无效上限", {"limits": {"memory": "0b", "cpus": "-1"}}, {"mem_limit", "cpus"}),
        ("有效双上限", {"limits": {"memory": "64m", "cpus": "1"}}, set()),
    )
    failed = []
    for label, resources, expected in cases:
        config = copy.deepcopy(SAMPLE)
        svc = config["services"]["df-server"]
        svc.pop("mem_limit")
        svc.pop("cpus")
        svc["deploy"] = {"resources": resources}
        actual = {
            f.field
            for f in check_rendered(config, allow, formal=True, bind_roots=roots)
            if f.rule == "D5"
        }
        if actual != expected:
            failed.append(f"D5 {label}")
    return failed


def _disjoint_combinations_self_test() -> list[str]:
    from unittest.mock import patch

    failures = []
    with tempfile.TemporaryDirectory(prefix="df-deploysep-combos-") as tmp:
        root = Path(tmp)
        (root / "deploy").mkdir()
        for combo in ZENS_COMBINATIONS:
            for rel in combo:
                (root / rel).write_text(
                    "${ZENS_DOMAIN:?需要域名}" if rel == ZENS_HTTPS else "services: {}",
                    encoding="utf-8",
                )

        def rendered(_root: Path, files: list[str], env: dict[str, str]) -> dict[str, object]:
            if ZENS_HTTPS in files:
                if env.get("ZENS_DOMAIN") != "placeholder":
                    failures.append("D8 HTTPS 组合必填变量未占位")
                return {"services": {"caddy": {"ports": [{"published": "8700"}]}}}
            return {"services": {}}

        # D8 真实入口(不是另写逻辑的测试辅助函数):基础组合干净,HTTPS 覆盖冲突。
        with patch(f"{__name__}.render", side_effect=rendered) as mock_render:
            hits = check_disjoint([SAMPLE], root)
            called = [tuple(call.args[1]) for call in mock_render.call_args_list]
        if called != list(ZENS_COMBINATIONS):
            failures.append("D8 未检查主程序全部五种叠加")
        if len(hits) != 2 or any(f.field != "ports" or ZENS_HTTPS not in f.message for f in hits):
            failures.append("D8 未识别 HTTPS 覆盖单独/叠加冲突")
    return failures


def _placeholders_ok() -> bool:
    text = "x: ${A:?必填}\ny: ${B?必填}\nz: ${C:-8080}\n"
    with tempfile.TemporaryDirectory() as tmp:
        compose = Path(tmp) / "c.yml"
        compose.write_text(text, encoding="utf-8")
        return set(required_placeholders(compose)) == {"A", "B"}


def _disjoint_pair(ours: dict[str, object], theirs: dict[str, object]) -> list[Finding]:
    zn, zv, zp = _names(theirs)
    n, v, p = _names(ours)
    return [
        Finding("D8", "-", label, item)
        for label, x, y in (("networks", n, zn), ("volumes", v, zv), ("ports", p, zp))
        for item in sorted(x & y)
    ]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="数据基座侧部署分离检查(16 §5.4)")
    parser.add_argument("--zens-dir", type=Path)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.self_test:
            return self_test()
        return run(ROOT, args.zens_dir, args.json)
    except UsageError as exc:
        print(f"check_deploy_separation:{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
