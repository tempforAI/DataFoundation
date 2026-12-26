#!/usr/bin/env python3
"""许可证扫描与 SBOM(02 §9、17 §2.1「许可证扫描规格」、15:V-17、15:V-19)。只用标准库。

输入
  - Python:锁定环境(缺省 server/.venv)里每个包的 License-Expression、分类器、License 字段;
    哪些算产品组件、哪些算开发专用,按 server/requirements.lock
    与 server/requirements-dev.lock 区分。
  - 前端:web/package-lock.json 每个包的 license 字段;`"dev": true` 的为开发专用。
  - DuckDB 预装扩展:deploy/duckdb-extensions.lock(P1-19 落地后读其许可证列;之前不存在则只提示)。
  - 测试镜像:scripts/license-exceptions.json 的 test_images(只登记,不判定)。
规则
  允许 MIT、MIT-0、Apache-2.0、BSD-2-Clause、BSD-3-Clause、0BSD、PSF-2.0、PostgreSQL、ISC(17 §9 B4);
  LGPL 只在例外清单登记后放行;GPL、AGPL、ELv2、BSL、SSPL 及带商标、署名附加条款的变体一律拒绝;
  读不出许可证 = 拒绝;既不在允许类、也不在禁止清单的(如 MPL-2.0)同样拒绝,除非例外清单登记。
  例外清单 status=待批:本机闸门放行并单列;`--release` 下判失败(17 §9)。
  开发与测试专用组件按 18 K-10 推荐口径【假设】单列报告、不判定。
输出
  包名、版本、许可证、结论四列;任一拒绝或未知退出码 1;`--sbom <文件>` 另写 CycloneDX 1.5 JSON。
用法
  python3 scripts/check_licenses.py [--release] [--sbom 路径] [--site-packages 目录]
  python3 scripts/check_licenses.py --self-test
"""

from __future__ import annotations

import argparse
import email.parser
import json
import re
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXCEPTIONS = ROOT / "scripts" / "license-exceptions.json"

ALLOWED = {
    "MIT",
    "MIT-0",
    "Apache-2.0",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "0BSD",
    "PSF-2.0",
    "Python-2.0",
    "PostgreSQL",
    "ISC",
}
# Python-2.0 即 PSF 许可证的 SPDX 名(02 §9「PSF」类)。
DENIED_PATTERNS = (
    re.compile(r"^(A|L)?GPL"),  # GPL、AGPL;LGPL 另行处理(见 classify)
    re.compile(r"^AGPL"),
    re.compile(r"^Elastic"),
    re.compile(r"^ELv2$"),
    re.compile(r"^BUSL|^BSL-1"),
    re.compile(r"^SSPL"),
    re.compile(r"Commons-Clause", re.I),
    re.compile(r"^BSD-4-Clause"),  # 广告条款 = 署名附加
    re.compile(r"^JSON$"),  # 「不得用于作恶」附加条款
)
CLASSIFIER_MAP = {
    "MIT License": "MIT",
    "MIT No Attribution License (MIT-0)": "MIT-0",
    "Apache Software License": "Apache-2.0",
    "BSD License": "BSD-3-Clause",
    "Python Software Foundation License": "PSF-2.0",
    "PostgreSQL License": "PostgreSQL",
    "ISC License (ISCL)": "ISC",
    "Mozilla Public License 2.0 (MPL 2.0)": "MPL-2.0",
    "GNU Lesser General Public License v2 (LGPLv2)": "LGPL-2.0",
    "GNU Lesser General Public License v2 or later (LGPLv2+)": "LGPL-2.0-or-later",
    "GNU Lesser General Public License v3 (LGPLv3)": "LGPL-3.0",
    "GNU General Public License v2 (GPLv2)": "GPL-2.0",
    "GNU General Public License v3 (GPLv3)": "GPL-3.0",
    "GNU Affero General Public License v3": "AGPL-3.0",
}
SHORT_NAMES = {
    "mit": "MIT",
    "mit license": "MIT",
    "the mit license": "MIT",
    "expat": "MIT",
    "apache 2.0": "Apache-2.0",
    "apache-2.0": "Apache-2.0",
    "apache license 2.0": "Apache-2.0",
    "apache license, version 2.0": "Apache-2.0",
    "apache software license": "Apache-2.0",
    "bsd": "BSD-3-Clause",
    "bsd license": "BSD-3-Clause",
    "new bsd": "BSD-3-Clause",
    "bsd-3-clause": "BSD-3-Clause",
    "3-clause bsd": "BSD-3-Clause",
    "bsd-2-clause": "BSD-2-Clause",
    "psf": "PSF-2.0",
    "psf-2.0": "PSF-2.0",
    "isc": "ISC",
    "isc license": "ISC",
    "postgresql": "PostgreSQL",
    "mpl-2.0": "MPL-2.0",
    "mpl 2.0": "MPL-2.0",
}
VENV_TOOLING = {"pip", "setuptools", "wheel"}


@dataclass
class Component:
    ecosystem: str  # pypi / npm / duckdb-extension / image
    name: str
    version: str
    license: str  # 规范化后的表达式;读不出为 "UNKNOWN"
    scope: str  # product / dev
    verdict: str = ""
    note: str = ""
    hashes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- 许可证识别


def normalize_text(text: str) -> str:
    """把 License 字段(可能是全文)识别成 SPDX 名;识别不了返回 UNKNOWN。"""
    stripped = text.strip()
    if not stripped or stripped.upper() in ("UNKNOWN", "NONE"):
        return "UNKNOWN"
    lowered = stripped.lower()
    if "\n" not in stripped and len(stripped) <= 80:
        if lowered in SHORT_NAMES:
            return SHORT_NAMES[lowered]
        if re.fullmatch(r"[A-Za-z0-9.+\-() ]+", stripped) and " " not in stripped.strip("()"):
            return stripped  # 已经像 SPDX 名
    upper = stripped.upper()
    if "GNU LESSER GENERAL PUBLIC LICENSE" in upper:
        return (
            "LGPL-2.1" if "VERSION 2.1" in upper else "LGPL-3.0" if "VERSION 3" in upper else "LGPL"
        )
    if "GNU AFFERO GENERAL PUBLIC LICENSE" in upper:
        return "AGPL-3.0"
    if "GNU GENERAL PUBLIC LICENSE" in upper:
        return "GPL-3.0" if "VERSION 3" in upper else "GPL-2.0"
    if "APACHE LICENSE" in upper and "VERSION 2.0" in upper:
        return "Apache-2.0"
    if "PERMISSION IS HEREBY GRANTED, FREE OF CHARGE" in upper:
        return "MIT"
    if "REDISTRIBUTION AND USE IN SOURCE AND BINARY FORMS" in upper:
        if "ADVERTISING MATERIALS" in upper:
            return "BSD-4-Clause"
        return "BSD-3-Clause" if "NEITHER THE NAME" in upper else "BSD-2-Clause"
    if "MOZILLA PUBLIC LICENSE" in upper and "2.0" in upper:
        return "MPL-2.0"
    return "UNKNOWN"


def python_license(meta: email.message.Message) -> str:
    expression = (meta.get("License-Expression") or "").strip()
    if expression:
        return expression
    from_classifiers = [
        CLASSIFIER_MAP[c.split(" :: ")[-1]]
        for c in meta.get_all("Classifier") or []
        if c.startswith("License :: ") and c.split(" :: ")[-1] in CLASSIFIER_MAP
    ]
    if from_classifiers:
        return " OR ".join(sorted(set(from_classifiers)))
    return normalize_text(meta.get("License") or "")


def _judge_atom(atom: str) -> str:
    """单个许可证名 → allowed / lgpl / denied / unlisted / unknown。"""
    atom = atom.strip().strip("()")
    base = atom.split(" WITH ")[0].strip()
    if base in ("UNKNOWN", ""):
        return "unknown"
    if base in ALLOWED:
        return "allowed"
    if base.startswith("LGPL"):
        return "lgpl"
    if any(p.search(base) for p in DENIED_PATTERNS):
        return "denied"
    return "unlisted"


def judge_expression(expression: str) -> str:
    """SPDX 表达式的结论:OR 取最宽松的一支,AND 取最严的一支。"""
    rank = {"allowed": 0, "lgpl": 1, "unlisted": 2, "unknown": 3, "denied": 4}
    expr = expression.replace("(", " ").replace(")", " ")
    alternatives = re.split(r"\s+OR\s+", expr)
    best = "denied"
    for alt in alternatives:
        parts = [p for p in re.split(r"\s+AND\s+", alt) if p.strip()]
        worst = max((_judge_atom(p) for p in parts), key=rank.__getitem__, default="unknown")
        if rank[worst] < rank[best]:
            best = worst
    return best


# ---------------------------------------------------------------- 输入收集


def read_lock(path: Path) -> dict[str, tuple[str, list[str]]]:
    """requirements 锁文件 → {规范名: (版本, [sha256…])}。"""
    result: dict[str, tuple[str, list[str]]] = {}
    current = ""
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        match = re.match(r"^([A-Za-z0-9_.\-]+)==([^\s\\;]+)", line)
        if match:
            current = canonical(match.group(1))
            result[current] = (match.group(2), [])
        for digest in re.findall(r"--hash=sha256:([0-9a-f]{64})", line):
            if current:
                result[current][1].append(digest)
    return result


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def find_site_packages(venv: Path) -> Path:
    candidates = sorted(venv.glob("lib/python3*/site-packages"))
    if not candidates:
        raise SystemExit(
            f"check_licenses: 找不到锁定环境 {venv}(先按 server/requirements-dev.lock 安装)"
        )
    return candidates[0]


def python_components(
    site: Path, product_lock: Path, dev_lock: Path
) -> tuple[list[Component], list[str]]:
    product = read_lock(product_lock)
    full = read_lock(dev_lock)
    problems: list[str] = []
    installed: dict[str, email.message.Message] = {}
    for meta_file in site.glob("*.dist-info/METADATA"):
        meta = email.parser.Parser().parsestr(
            meta_file.read_text(encoding="utf-8", errors="replace")
        )
        installed[canonical(meta.get("Name", meta_file.parent.name))] = meta
    components: list[Component] = []
    for name, (version, hashes) in sorted(full.items()):
        meta = installed.get(name)
        if meta is None:
            problems.append(f"锁文件里的 {name}=={version} 没有安装在锁定环境里,读不出许可证")
            continue
        if meta.get("Version") != version:
            problems.append(f"{name}:环境版本 {meta.get('Version')} 与锁文件 {version} 不一致")
        scope = "product" if name in product else "dev"
        components.append(
            Component(
                "pypi", meta.get("Name", name), version, python_license(meta), scope, hashes=hashes
            )
        )
    extra = sorted(set(installed) - set(full) - VENV_TOOLING)
    if extra:
        problems.append(f"锁定环境里有锁文件之外的包:{', '.join(extra)}")
    return components, problems


def npm_components(lock_path: Path) -> list[Component]:
    data = json.loads(lock_path.read_text(encoding="utf-8"))
    components: list[Component] = []
    for key, info in sorted(data.get("packages", {}).items()):
        if not key:  # 根项目自身
            continue
        name = info.get("name") or key.split("node_modules/")[-1]
        license_field = info.get("license")
        if isinstance(license_field, dict):
            license_field = license_field.get("type")
        license_text = str(license_field) if license_field else "UNKNOWN"
        scope = "dev" if info.get("dev") or info.get("devOptional") else "product"
        integrity = info.get("integrity", "")
        components.append(
            Component(
                "npm", name, info.get("version", "?"), license_text, scope, hashes=[integrity]
            )
        )
    return components


def extension_components(lock_path: Path) -> list[Component]:
    """deploy/duckdb-extensions.lock:每行「扩展名 版本 sha256 许可证」。

    格式见 14 §2.1,由 P1-19 落地。
    """
    components = []
    for line in lock_path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 4:
            raise SystemExit(f"check_licenses: {lock_path.name} 行格式不对:{line!r}")
        components.append(
            Component(
                "duckdb-extension",
                parts[0],
                parts[1],
                ("MIT AND LGPL-2.1" if parts[3] == "MIT+LGPL-2.1" else parts[3]),
                "product",
                hashes=[parts[2]],
            )
        )
    return components


# ---------------------------------------------------------------- 判定


def apply_rules(
    components: list[Component], exceptions: dict[str, object], release: bool
) -> list[str]:
    entries = {
        (e["ecosystem"], canonical(e["name"]), e["version"]): e  # type: ignore[index]
        for e in exceptions.get("packages", [])  # type: ignore[union-attr]
    }
    judged_dev = bool(exceptions.get("dev_only_policy", {}).get("judged", False))  # type: ignore[union-attr]
    failures: list[str] = []
    for comp in components:
        result = judge_expression(comp.license)
        entry = entries.get((comp.ecosystem, canonical(comp.name), comp.version))
        if comp.scope == "dev" and not judged_dev:
            comp.verdict = "单列(开发专用)"
            comp.note = f"按 K-10 不判定;若按产品判定为 {result}"
            continue
        if result == "allowed":
            comp.verdict = "通过"
        elif entry is not None and result in ("lgpl", "unlisted", "unknown"):
            status = entry.get("status")
            if status == "已批" and entry.get("approver") and entry.get("date"):
                comp.verdict = "例外放行"
            elif status == "待批" and not release:
                comp.verdict = "例外待批"
            else:
                comp.verdict = "拒绝"
                failures.append(f"{comp.name} {comp.version}:例外状态 {status!r},发版前必须已批")
            comp.note = str(entry.get("note", ""))[:60]
        else:
            comp.verdict = "拒绝"
            reason = {
                "lgpl": "LGPL 未登记例外",
                "denied": "红线许可证",
                "unknown": "读不出许可证",
                "unlisted": "不在允许类",
            }[result]
            failures.append(
                f"{comp.ecosystem}:{comp.name} {comp.version} [{comp.license}] {reason}"
            )
    return failures


def report(components: list[Component], images: list[dict[str, str]]) -> None:
    def table(title: str, rows: list[Component]) -> None:
        print(f"== {title}({len(rows)})")
        for c in rows:
            suffix = f"  ({c.note})" if c.note else ""
            print(
                f"  {c.ecosystem:<16} {c.name:<36} {c.version:<14} {c.license:<28} "
                f"{c.verdict}{suffix}"
            )

    product = [c for c in components if c.scope == "product"]
    table("产品组件", [c for c in product if not c.verdict.startswith("例外")])
    table("例外清单里的组件(LGPL 与待批)", [c for c in product if c.verdict.startswith("例外")])
    table("开发与测试专用依赖(18 K-10 单列,不判定)", [c for c in components if c.scope == "dev"])
    print(f"== 测试镜像(只登记,不随产品分发)({len(images)})")
    for image in images:
        print(f"  {image['image']:<46} {image['license']:<40} {image.get('use', '')}")


def write_sbom(path: Path, components: list[Component]) -> None:
    purl_type = {"pypi": "pypi", "npm": "npm"}
    items = []
    for c in components:
        item: dict[str, object] = {
            "type": "library",
            "name": c.name,
            "version": c.version,
            "scope": "required" if c.scope == "product" else "excluded",
            "licenses": [{"expression": c.license}],
            "properties": [{"name": "df:verdict", "value": c.verdict}]
            + [{"name": "df:lock-hash", "value": h} for h in c.hashes if h],
        }
        if c.ecosystem in purl_type:
            item["purl"] = f"pkg:{purl_type[c.ecosystem]}/{c.name}@{c.version}"
        items.append(item)
    sbom = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{uuid.uuid4()}",
        "version": 1,
        "metadata": {"component": {"type": "application", "name": "datafoundation"}},
        "components": items,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sbom, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"== SBOM 已写出:{path.relative_to(ROOT) if path.is_relative_to(ROOT) else path.name}")


def run(
    root: Path, site: Path | None, exceptions_path: Path, release: bool, sbom: Path | None
) -> int:
    exceptions = json.loads(exceptions_path.read_text(encoding="utf-8"))
    server = root / "server"
    site = site or find_site_packages(server / ".venv")
    components, problems = python_components(
        site, server / "requirements.lock", server / "requirements-dev.lock"
    )
    web_lock = root / "web" / "package-lock.json"
    if web_lock.exists():
        components += npm_components(web_lock)
    else:
        problems.append("缺 web/package-lock.json:前端依赖无法扫描")
    ext_lock = root / "deploy" / "duckdb-extensions.lock"
    if ext_lock.exists():
        extensions = extension_components(ext_lock)
        arm_lock = root / "deploy" / "duckdb-extensions.linux_arm64.lock"
        if arm_lock.exists():
            arm = {(c.name, c.version, c.license): c for c in extension_components(arm_lock)}
            for item in extensions:
                other = arm.pop((item.name, item.version, item.license), None)
                if other is None:
                    problems.append("arm64 扩展锁与 amd64 名称/版本/许可证不一致:" + item.name)
                else:
                    item.hashes.extend(other.hashes)
            if arm:
                problems.append("arm64 扩展锁有多余组件")
        components += extensions
    else:
        print("== DuckDB 预装扩展:deploy/duckdb-extensions.lock 尚未建立(P1-19 落地),本次不含扩展")
    failures = apply_rules(components, exceptions, release) + problems
    report(components, exceptions.get("test_images", []))
    if sbom is not None:
        write_sbom(sbom, components)
    counts = {
        v: sum(1 for c in components if c.verdict == v)
        for v in ("通过", "例外放行", "例外待批", "拒绝")
    }
    print("DF-LICENSE-SUMMARY " + " ".join(f"{k}={v}" for k, v in counts.items()))
    if failures:
        print("许可证扫描失败:")
        for line in failures:
            print(f"  - {line}")
        return 1
    print("许可证扫描通过。")
    return 0


# ---------------------------------------------------------------- 自测(17:17-04)


def _fake_dist(site: Path, name: str, version: str, headers: dict[str, str]) -> None:
    dist = site / f"{name}-{version}.dist-info"
    dist.mkdir(parents=True)
    lines = ["Metadata-Version: 2.4", f"Name: {name}", f"Version: {version}"]
    lines += [f"{k}: {v}" for k, v in headers.items()]
    (dist / "METADATA").write_text("\n".join(lines) + "\n", encoding="utf-8")


def self_test() -> int:
    with tempfile.TemporaryDirectory(prefix="df-license-selftest-") as tmp:
        root = Path(tmp)
        site = root / "site"
        (root / "server").mkdir()
        (root / "web").mkdir()
        _fake_dist(site, "okpkg", "1.0", {"License-Expression": "MIT"})
        _fake_dist(site, "dual", "1.0", {"License-Expression": "GPL-3.0-only OR Apache-2.0"})
        _fake_dist(
            site,
            "gplpkg",
            "1.0",
            {"Classifier": "License :: OSI Approved :: GNU General Public License v3 (GPLv3)"},
        )
        _fake_dist(site, "mystery", "1.0", {})
        _fake_dist(
            site, "lgplpkg", "2.0", {"License": "GNU LESSER GENERAL PUBLIC LICENSE\n Version 2.1"}
        )
        _fake_dist(site, "devgpl", "1.0", {"License-Expression": "GPL-3.0-only"})
        product = "okpkg==1.0\ndual==1.0\ngplpkg==1.0\nmystery==1.0\nlgplpkg==2.0\n"
        (root / "server" / "requirements.lock").write_text(product, encoding="utf-8")
        (root / "server" / "requirements-dev.lock").write_text(
            product + "devgpl==1.0\n", encoding="utf-8"
        )
        (root / "web" / "package-lock.json").write_text(
            json.dumps(
                {
                    "packages": {
                        "": {},
                        "node_modules/a": {"version": "1.0.0", "license": "(MIT OR CC0-1.0)"},
                        "node_modules/b": {"version": "1.0.0", "license": "AGPL-3.0"},
                    }
                }
            ),
            encoding="utf-8",
        )
        exc = root / "exc.json"
        entry = {
            "ecosystem": "pypi",
            "name": "lgplpkg",
            "version": "2.0",
            "license": "LGPL-2.1",
            "note": "自测",
            "status": "待批",
            "approver": "",
            "date": "",
        }
        exc.write_text(
            json.dumps({"packages": [entry], "dev_only_policy": {"judged": False}}),
            encoding="utf-8",
        )

        import contextlib
        import io

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            rc_commit = run(root, site, exc, release=False, sbom=root / "sbom.json")
            rc_release = run(root, site, exc, release=True, sbom=None)
        out = buffer.getvalue()
        checks = {
            "植入 GPL 依赖时失败": rc_commit == 1 and "gplpkg 1.0 [GPL-3.0] 红线许可证" in out,
            "读不出许可证时失败": "mystery 1.0 [UNKNOWN] 读不出许可证" in out,
            "前端 AGPL 依赖被拒": "npm:b 1.0.0 [AGPL-3.0] 红线许可证" in out,
            "OR 表达式取宽松一支放行": "dual "
            not in "".join(row for row in out.splitlines() if "拒绝" in row),
            "LGPL 例外放行并单列": "例外清单里的组件" in out
            and "lgplpkg" in out
            and "例外待批" in out,
            "发版模式下待批判失败": rc_release == 1 and "例外状态 '待批',发版前必须已批" in out,
            "开发专用不判定": "devgpl" in out and "单列(开发专用)" in out,
            "SBOM 写出": (root / "sbom.json").exists()
            and json.loads((root / "sbom.json").read_text(encoding="utf-8"))["bomFormat"]
            == "CycloneDX",
        }
        # 干净样本:只留允许许可证,必须通过。
        clean = root / "clean"
        (clean / "server").mkdir(parents=True)
        (clean / "web").mkdir()
        clean_site = clean / "site"
        _fake_dist(clean_site, "okpkg", "1.0", {"License-Expression": "MIT"})
        (clean / "server" / "requirements.lock").write_text("okpkg==1.0\n", encoding="utf-8")
        (clean / "server" / "requirements-dev.lock").write_text("okpkg==1.0\n", encoding="utf-8")
        (clean / "web" / "package-lock.json").write_text('{"packages": {}}', encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            checks["干净样本通过"] = run(clean, clean_site, exc, release=True, sbom=None) == 0
    failed = [name for name, ok in checks.items() if not ok]
    if failed:
        print("check_licenses 自测失败:" + "、".join(failed))
        print(out)
        return 1
    print(f"check_licenses 自测通过({len(checks)} 项)")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--release", action="store_true", help="发版前模式:例外待批判失败")
    parser.add_argument("--sbom", type=Path, help="写出 CycloneDX SBOM 的路径")
    parser.add_argument(
        "--site-packages", type=Path, help="锁定环境的 site-packages(缺省 server/.venv)"
    )
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test()
    return run(ROOT, args.site_packages, EXCEPTIONS, args.release, args.sbom)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
