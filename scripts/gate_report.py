#!/usr/bin/env python3
"""期闸门与发版前的闸门报告(17 §8.4、17-11、17-12;00 §6.3)。只用标准库。

由 `scripts/gate.sh phase <n>` / `release` 在跑完之后调用,写 research/gates/<期或版本>-<日期>.md:
  - 每层通过、失败、跳过数(来自 .gate-out/summary.tsv)
  - 各模块行与分支覆盖实测值(来自 .gate-out/coverage.txt,原样照录)
  - 验收要点编号 → 用例的反查表(来自 .gate-out/req-index.json)
  - 本期与前期全部清单条目(17 §7.0 回归继承),结论与证据两列留给执行人填写:脚本不替人打勾(17 §1.3)
报告不含本机绝对路径、密钥与口令(17 §8.4):只写仓库内相对路径与提交号。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# 17 §7.1–§7.5 是期零到期四的清单,§7.6 是发版前清单。
SECTION_OF = {"0": "7.1", "1": "7.2", "2": "7.3", "3": "7.4", "4": "7.5", "release": "7.6"}
ITEM = re.compile(r"^- \[ \] \*\*(G[0-9R]+-[^*]+)\*\*\s*(.*)$")


def checklist(doc: str, section: str) -> list[tuple[str, str]]:
    match = re.search(rf"^### {re.escape(section)} .*?$(.*?)(?=^### |\Z)", doc, re.M | re.S)
    if not match:
        return []
    items = []
    for line in match.group(1).splitlines():
        found = ITEM.match(line.strip())
        if found:
            items.append((found.group(1), found.group(2)))
    return items


def sections_for(kind: str) -> list[str]:
    if kind == "release":
        return ["7.6"]
    return [SECTION_OF[str(n)] for n in range(int(kind) + 1)]


def git(*args: str) -> str:
    done = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)
    return done.stdout.strip()


def cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def build(kind: str, gate_out: Path, today: dt.date) -> str:
    doc = next(ROOT.glob("docs/17-*.md")).read_text(encoding="utf-8")
    title = "发版前" if kind == "release" else f"期{'零一二三四'[int(kind)]}"
    lines = [
        f"# 闸门报告:{title}({today.isoformat()})",
        "",
        f"- 提交:`{git('rev-parse', '--short', 'HEAD')}`;"
        f"分支:`{git('rev-parse', '--abbrev-ref', 'HEAD')}`",
        f"- 命令:`scripts/gate.sh {'release' if kind == 'release' else 'phase ' + kind}`",
        "- 结论与证据两列由执行人逐条填写;「通过」没有证据视同未通过(17 §7.0 第 2 条)。",
        "",
        "## 1. 各层结果(自动)",
        "",
        "| 层 | 通过 | 失败 | 跳过 | 说明 |",
        "|---|---|---|---|---|",
    ]
    summary = gate_out / "summary.tsv"
    for row in summary.read_text(encoding="utf-8").splitlines() if summary.exists() else []:
        parts = (row.split("\t") + [""] * 5)[:5]
        lines.append("| " + " | ".join(cell(p) for p in parts) + " |")
    lines += ["", "## 2. 覆盖率实测(自动,17-12)", "", "```text"]
    coverage = gate_out / "coverage.txt"
    lines += (
        coverage.read_text(encoding="utf-8").splitlines() if coverage.exists() else ["(未生成)"]
    )
    lines += ["```", "", "覆盖缺口(未覆盖的行与分支、原因、计划):待填", ""]
    lines += ["## 3. 清单逐条(17 §7,含前期回归继承)", ""]
    for section in sections_for(kind):
        items = checklist(doc, section)
        lines += [
            f"### 17 §{section}",
            "",
            "| 编号 | 条目 | 结论 | 证据位置 |",
            "|---|---|---|---|",
        ]
        lines += [f"| {code} | {cell(text)[:160]} | 待填 | 待填 |" for code, text in items]
        lines.append("")
    lines += ["## 4. 验收要点 → 用例反查(自动,17-11)", ""]
    index_file = gate_out / "req-index.json"
    index = json.loads(index_file.read_text(encoding="utf-8")) if index_file.exists() else {}
    lines += ["| 验收要点 | 用例数 | 首个用例 |", "|---|---|---|"]
    lines += [f"| {req} | {len(tests)} | `{cell(tests[0])}` |" for req, tests in index.items()]
    lines += [
        "",
        "演练与人工核对类要点不在上表,执行人在第 3 节对应条目的「证据位置」写演练记录路径。",
        "",
        "## 5. 未过条目与处置",
        "",
        "待填(按 17 §8、16 §1.4 处置)。",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="写闸门报告(17 §8.4)")
    parser.add_argument("--kind", required=True, choices=[*SECTION_OF])
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--gate-out", type=Path, required=True)
    args = parser.parse_args(argv)
    today = dt.datetime.now(dt.UTC).date()
    name = (
        "release" if args.kind == "release" else f"phase{args.kind}"
    ) + f"-{today.isoformat()}.md"
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / name).write_text(build(args.kind, args.gate_out, today), encoding="utf-8")
    print(f"闸门报告已写:{name}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
