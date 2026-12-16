#!/usr/bin/env python3
"""按模块的覆盖率门槛(17 §2.1【假设 B3】、17-12)。只用标准库,读 coverage.py 的 JSON 报告。

用法(闸门 L1 里由 gate.sh 调用):
  cd server && coverage run -m pytest -m "not live" && coverage json -o ../.gate-out/coverage.json
  python3 scripts/check_coverage.py .gate-out/coverage.json
规则:gateway、policy、bridge、actions、connect 行覆盖 ≥ 90%,低于即失败;其余模块只报告。
      分支覆盖如实报告。覆盖率不四舍五入到门槛(17 §8):比较用原始分数。
      没有可执行语句的模块(骨架期的空包)报告「0 条语句」,不算达标也不算缺口。
      pyproject 的 [tool.coverage.run] omit 里每个被剔除的路径逐个列出(17-12 要求写明理由)。
"""

from __future__ import annotations

import json
import sys
import tomllib
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
THRESHOLD = Fraction(90, 100)
SAFETY = ("gateway", "policy", "bridge", "actions", "connect")


def module_of(path: str) -> str:
    parts = Path(path).as_posix().split("/")
    if "datafoundation" not in parts:
        return "?"
    rest = parts[parts.index("datafoundation") + 1 :]
    return rest[0] if len(rest) > 1 else "(根)"


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("用法:check_coverage.py <coverage.json>", file=sys.stderr)
        return 2
    report = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    totals: dict[str, list[int]] = {}
    for path, data in report["files"].items():
        summary = data["summary"]
        row = totals.setdefault(module_of(path), [0, 0, 0, 0, 0])
        row[0] += summary["num_statements"]
        row[1] += summary["covered_lines"]
        row[2] += summary.get("num_branches", 0)
        row[3] += summary.get("covered_branches", 0)
        row[4] += summary["missing_lines"]
    failures = []
    print(f"{'模块':<12} {'行覆盖':>14} {'分支覆盖':>14} {'未覆盖行':>8}  门槛")
    for module in sorted(totals):
        stmts, covered, branches, bcovered, missing = totals[module]
        line = (
            f"{covered}/{stmts} {float(Fraction(covered, stmts)) * 100:.2f}%"
            if stmts
            else "0 条语句"
        )
        branch = f"{bcovered}/{branches}" if branches else "—"
        gate = "≥90%" if module in SAFETY else "只报告"
        print(f"{module:<12} {line:>14} {branch:>14} {missing:>8}  {gate}")
        if module in SAFETY and stmts and Fraction(covered, stmts) < THRESHOLD:
            failures.append(f"{module} 行覆盖 {covered}/{stmts} 低于 90%")
    for module in SAFETY:
        if module not in totals:
            failures.append(f"{module} 不在覆盖报告里(包被剔除或未纳入 source)")
    pyproject = tomllib.loads((ROOT / "server" / "pyproject.toml").read_text(encoding="utf-8"))
    omitted = pyproject.get("tool", {}).get("coverage", {}).get("run", {}).get("omit", [])
    print("剔除的文件:" + ("、".join(omitted) if omitted else "无"))
    if failures:
        print("覆盖率门槛未达标:" + ";".join(failures))
        return 1
    print("覆盖率门槛通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
