"""测试设施不进正式编排与产品镜像(17 §5.3;16 SEP-3.8「没有故障代理与样例主程序桩服务」)。

架构守卫 `test-facility` 管 Python 代码;这里按文本扫部署文件:`deploy/` 下除测试与联调覆盖文件
(`docker-compose.test*.yml`、`docker-compose.joint*.yml`,口径同 scripts/check_deploy_separation.py)
之外的所有文件,以及各处 Dockerfile。正式编排由 P1-19 落地,落地前扫描范围里可能一个文件都没有,
所以反例用例证明规则本身生效,真实扫描保证将来加进来的文件也受约束。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.arch.guards import TEST_FACILITY_STRINGS

REPO = Path(__file__).resolve().parents[3]
NON_FORMAL = re.compile(r"docker-compose\.(test|joint)[^/]*\.yml$")
# scripts/test-deps.sh 写出的本机文件(已被 .gitignore 忽略),属于测试依赖,不是正式编排
TEST_DEPS_LOCAL = re.compile(r"/\.test-deps\.[a-z]+$")
# 镜像里不该出现测试目录(复制进去就等于把桩装进了产品)
COPY_TESTS = re.compile(r"^\s*(COPY|ADD)\b.*\b(server/)?tests\b", re.MULTILINE)


def formal_deploy_files(root: Path = REPO) -> list[Path]:
    files = [p for p in (root / "deploy").rglob("*") if p.is_file()]
    files += [
        p
        for p in root.rglob("Dockerfile*")
        if not {".venv", "node_modules"} & set(p.parts) and p.is_file()
    ]
    return sorted(
        {
            p
            for p in files
            if not NON_FORMAL.search(p.as_posix()) and not TEST_DEPS_LOCAL.search(p.as_posix())
        }
    )


def check_text(rel: str, text: str) -> list[str]:
    found = [f"{rel}: 引用测试设施 {m!r}" for m in TEST_FACILITY_STRINGS if m in text]
    if "Dockerfile" in rel and COPY_TESTS.search(text):
        found.append(f"{rel}: 镜像复制了测试目录")
    return found


def test_formal_deploy_files_have_no_test_facility() -> None:
    violations: list[str] = []
    for path in formal_deploy_files():
        rel = path.relative_to(REPO).as_posix()
        violations += check_text(rel, path.read_text(encoding="utf-8", errors="replace"))
    assert violations == [], "\n".join(violations)


@pytest.mark.parametrize(
    ("rel", "text"),
    [
        (
            "deploy/docker-compose.yml",
            "services:\n  zens-stub:\n    command: python -m tests.stubs.zens_stub\n",
        ),
        (
            "deploy/docker-compose.prod.yml",
            "services:\n  proxy:\n    command: scripts/drill/faultproxy.py\n",
        ),
        ("deploy/df-server.env.example", "DF_BRIDGE_ADMIN=http://zens/_stub/reset\n"),
        ("server/Dockerfile", "FROM python:3.12-slim\nCOPY server/tests /app/tests\n"),
    ],
)
def test_counterexamples_are_caught(rel: str, text: str) -> None:
    assert check_text(rel, text)


def test_allowed_and_excluded_files() -> None:
    assert check_text("deploy/docker-compose.yml", "services:\n  df-server:\n    image: df\n") == []
    assert (
        check_text("server/Dockerfile", "FROM python:3.12-slim\nCOPY server/datafoundation /app\n")
        == []
    )
    assert NON_FORMAL.search("deploy/docker-compose.test-deps.yml")
    assert NON_FORMAL.search("deploy/docker-compose.joint.yml")
    assert not NON_FORMAL.search("deploy/docker-compose.yml")
    assert TEST_DEPS_LOCAL.search("deploy/.test-deps.env")
