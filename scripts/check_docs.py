#!/usr/bin/env python3
"""改过的文档检查(00 §6.1「文档」层、17-14)。只用标准库;渲染 mermaid 时调用本机渲染工具。

  python3 scripts/check_docs.py [--base <提交>]  缺省与 main 的分叉点比较,另加工作区改动与未跟踪文件
  python3 scripts/check_docs.py --self-test
检查对象:相对基线改过的 .md 文件。
  1 每个 mermaid 图块前一行(跳过空行)是 `<!-- name: <文档号>-<图名> -->`
  2 mermaid 图块渲染 0 错误:渲染工具取 DF_MMDC 或 PATH 上的 mmdc(@mermaid-js/mermaid-cli);
    改过的文档里有图块而本机没有渲染工具时判失败,并提示安装方法(不静默放过)
  3 不含本机绝对路径(/home/、/Users/、/root/、盘符路径)
退出码:0 通过;1 有问题;2 用法或环境错误。
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAME_COMMENT = re.compile(r"^<!-- name: \S+ -->$")
LOCAL_PATH = re.compile(r"(?<![\w.])(/home/[a-z]|/Users/[A-Za-z]|/root/|[A-Za-z]:\\\\[A-Za-z])")
FENCE = re.compile(r"^(```+|~~~+)\s*(\S*)")


def git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args], cwd=root, capture_output=True, check=False
    )
    return done.stdout.decode("utf-8") if done.returncode == 0 else ""


def changed_docs(root: Path, base: str | None) -> list[str]:
    if base is None:
        base = git(root, "merge-base", "HEAD", "main").strip() or "HEAD"
    names = set(git(root, "diff", "--name-only", "--diff-filter=AMR", base).splitlines())
    names |= set(git(root, "ls-files", "--others", "--exclude-standard").splitlines())
    return sorted(n for n in names if n.endswith(".md") and (root / n).is_file())


def mermaid_blocks(text: str) -> list[tuple[int, str, str]]:
    """返回 (起始行号, 前一非空行, 图块内容)。"""
    lines = text.splitlines()
    blocks = []
    index = 0
    while index < len(lines):
        match = FENCE.match(lines[index])
        if not match:
            index += 1
            continue
        fence, lang = match.group(1), match.group(2)
        end = index + 1
        while end < len(lines) and not lines[end].startswith(fence):
            end += 1
        if lang == "mermaid":
            previous = next((lines[j] for j in range(index - 1, -1, -1) if lines[j].strip()), "")
            blocks.append((index + 1, previous.strip(), "\n".join(lines[index + 1 : end])))
        index = end + 1
    return blocks


def renderer() -> list[str] | None:
    configured = os.environ.get("DF_MMDC", "")
    if configured:
        return configured.split()
    found = shutil.which("mmdc")
    return [found] if found else None


def render(command: list[str], source: str) -> bool:
    with tempfile.TemporaryDirectory(prefix="df-docs-") as tmp:
        src = Path(tmp) / "in.mmd"
        src.write_text(source, encoding="utf-8")
        done = subprocess.run(
            [*command, "-q", "-i", str(src), "-o", str(Path(tmp) / "out.svg")],
            capture_output=True,
            check=False,
            timeout=120,
        )
        return done.returncode == 0 and (Path(tmp) / "out.svg").exists()


def check(
    root: Path, files: list[str], render_fn: Callable[[str], bool] | None = None
) -> tuple[list[str], int]:
    problems: list[str] = []
    pending: list[tuple[str, int, str]] = []
    for rel in files:
        text = (root / rel).read_text(encoding="utf-8")
        for number, line in enumerate(text.splitlines(), start=1):
            if LOCAL_PATH.search(line):
                problems.append(f"{rel}:{number} 含本机绝对路径")
        for start, previous, body in mermaid_blocks(text):
            if not NAME_COMMENT.match(previous):
                problems.append(f"{rel}:{start} mermaid 图块前缺 <!-- name: <文档号>-<图名> -->")
            pending.append((rel, start, body))
    if pending:
        command = renderer()
        if render_fn is None and command is not None:
            render_fn = lambda body: render(command, body)  # noqa: E731
        if render_fn is None:
            problems.append(
                f"改过的文档里有 {len(pending)} 个 mermaid 图块,本机没有渲染工具:"
                "装 @mermaid-js/mermaid-cli 并让 mmdc 在 PATH 上,或设 DF_MMDC"
            )
        else:
            for rel, start, body in pending:
                if not render_fn(body):
                    problems.append(f"{rel}:{start} mermaid 渲染失败")
    return problems, len(pending)


def self_test() -> int:
    good = "# 文\n\n<!-- name: 99-示例 -->\n```mermaid\nflowchart LR\n  A --> B\n```\n"
    cases = {
        "缺图名注释判失败": ("# 文\n\n```mermaid\nflowchart LR\n  A --> B\n```\n", 1),
        "本机绝对路径判失败": ("# 文\n\n见 /home/someone/x.md\n", 1),
        "无图块且干净通过": ("# 文\n\n正文 `/api/v1/x` 与 /tmp 不算本机目录。\n", 0),
        "有图名且渲染通过": (good, 0),
        "渲染失败判失败": (good.replace("A --> B", "坏图"), 1),
    }
    failed = []
    with tempfile.TemporaryDirectory(prefix="df-docs-selftest-") as tmp:
        root = Path(tmp)
        for name, (text, expected) in cases.items():
            (root / "a.md").write_text(text, encoding="utf-8")
            problems, _ = check(root, ["a.md"], render_fn=lambda body: "A --> B" in body)
            if len(problems) != expected:
                failed.append(f"{name}(得到 {problems})")
        blocks = mermaid_blocks(good)
        if len(blocks) != 1 or not NAME_COMMENT.match(blocks[0][1]):
            failed.append("图块与图名注释识别")
    if failed:
        print("check_docs 自测失败:" + "、".join(failed))
        return 1
    print(f"check_docs 自测通过({len(cases) + 1} 项)")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="改过的文档检查(00 §6.1)")
    parser.add_argument("--base", help="比较基线(缺省与 main 的分叉点)")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test()
    files = changed_docs(ROOT, args.base)
    problems, diagrams = check(ROOT, files)
    print(f"  改过的文档 {len(files)} 份,mermaid 图块 {diagrams} 个")
    for line in problems:
        print(f"  - {line}")
    print("check_docs:" + ("通过" if not problems else f"{len(problems)} 项问题"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
