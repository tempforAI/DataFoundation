#!/usr/bin/env python3
"""共用协议样例的中立性扫描(16:SEP-1.9,本仓库一侧;只用 Python 标准库)。

为什么要有:contract-tests/ 会原样导出到主程序仓库,主程序的中立性检查(《16》§3.4)扫到任何本仓库专有词都会
失败;在本仓库先对这个目录单独跑同一份硬禁词表,问题在出副本之前就暴露。

规则(与《16》§3.2、§3.4 对齐):
- 词表 scripts/contract-neutrality-words.txt,三类:literal-ci(不区分大小写)、literal-cs、regex(ASCII 语义);
- 缺省只扫 `git ls-files contract-tests/` 列出的已跟踪文件(未跟踪的临时文件不算),--root DIR 时递归扫 DIR
  (给导出的副本用);文件路径本身也扫;
- 每行先去掉含数字的 40 字以上编码串(摘要、base64 之类)再匹配,与主程序侧做法一致;
- 输出每处命中一行 `路径:行号 [hard] 词 行内容`(行内容截到 200 字),末行总数。

退出码:0 通过;1 有命中;2 用法或环境错误(不是 git 仓库、词表缺失)。
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from typing import NamedTuple

HERE = os.path.dirname(os.path.abspath(__file__))
WORDS = os.path.join(HERE, "contract-neutrality-words.txt")
SCOPE = "contract-tests"
_ENCODED = re.compile(r"[A-Za-z0-9+/=_-]{40,}")


class Rule(NamedTuple):
    kind: str
    word: str
    regex: re.Pattern[str]
    example: str


class UsageError(Exception):
    pass


def load_rules(path: str = WORDS) -> list[Rule]:
    if not os.path.exists(path):
        raise UsageError(f"词表不存在: {path}")
    rules = []
    with open(path, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            line = line.rstrip("\n")
            if not line.strip() or line.startswith("#"):
                continue
            parts = line.split("\t")
            kind, word = parts[0], parts[1] if len(parts) > 1 else ""
            if kind == "literal-ci":
                rx = re.compile(re.escape(word), re.IGNORECASE)
            elif kind == "literal-cs":
                rx = re.compile(re.escape(word))
            elif kind == "regex":
                rx = re.compile(word, re.ASCII)  # ASCII 语义的 \b,与主程序侧 grep 的字节匹配一致
            else:
                raise UsageError(f"{path}:{n}: 未知类型 {kind!r}")
            if not word:
                raise UsageError(f"{path}:{n}: 缺模式")
            example = parts[2] if len(parts) > 2 else word
            if not rx.search(example):
                raise UsageError(f"{path}:{n}: 自测样本 {example!r} 不命中自己的模式")
            rules.append(Rule(kind, word, rx, example))
    if not rules:
        raise UsageError(f"词表为空: {path}")
    return rules


def _strip_encoded(line: str) -> str:
    return _ENCODED.sub(lambda m: "" if any(c.isdigit() for c in m.group(0)) else m.group(0), line)


def scan_text(rel: str, text: str, rules: list[Rule]) -> list[str]:
    hits = []
    for n, line in enumerate([rel] + text.splitlines()):
        probe = _strip_encoded(line)
        for rule in rules:
            if rule.regex.search(probe):
                where = f"{rel}:{n}" if n else f"{rel}:路径"
                hits.append(f"{where} [hard] {rule.word} {line[:200]}")
    return hits


def tracked_files(repo: str) -> list[str]:
    proc = subprocess.run(["git", "-C", repo, "ls-files", "-z", "--", SCOPE + "/"], capture_output=True)
    if proc.returncode != 0:
        raise UsageError(f"不是 git 仓库或 git 不可用: {repo}")
    return sorted(p for p in proc.stdout.decode("utf-8").split("\0") if p)


def walk_files(root: str) -> list[str]:
    out = []
    for base, dirs, files in os.walk(root):
        dirs.sort()
        out += [os.path.relpath(os.path.join(base, f), root).replace(os.sep, "/") for f in sorted(files)]
    return out


def scan(base: str, files: list[str], rules: list[Rule]) -> list[str]:
    hits = []
    for rel in files:
        path = os.path.join(base, *rel.split("/"))
        if not os.path.isfile(path):
            continue  # 已跟踪但工作区里删掉的文件:随提交一起消失,不扫
        with open(path, "rb") as fh:
            text = fh.read().decode("utf-8", errors="replace")
        hits += scan_text(rel, text, rules)
    return hits


def run(repo: str | None, root: str | None, rules: list[Rule]) -> list[str]:
    if root is not None:
        return scan(root, walk_files(root), rules)
    assert repo is not None
    return scan(repo, tracked_files(repo), rules)


def report(hits: list[str]) -> int:
    for h in hits:
        print(h)
    print(f"neutrality: {len(hits)} hit(s)")
    return 1 if hits else 0


# ---------------------------------------------------------------- 自测


def self_test(repo: str, rules: list[Rule]) -> int:
    """临时 git 仓库:每个目录各植入每个硬禁词 → 全被抓;未跟踪文件不被扫;干净样本(当前样例集)零命中。"""
    checks: list[tuple[str, list[str]]] = []
    with tempfile.TemporaryDirectory() as tmp:
        _git(tmp, "init", "-q")
        sample_src = os.path.join(repo, SCOPE)
        if os.path.isdir(sample_src):
            shutil.copytree(sample_src, os.path.join(tmp, SCOPE),
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        dirs = sorted({os.path.dirname(f) for f in walk_files(os.path.join(tmp, SCOPE))} | {"", "tools"})
        _git(tmp, "add", "-A")
        _git(tmp, "commit", "-q", "-m", "clean", "--allow-empty", "--no-gpg-sign")
        clean = run(tmp, None, rules)
        checks.append(("干净样本(当前已跟踪的样例集)零命中", clean))
        planted: dict[str, Rule] = {}
        for d in dirs:
            for i, rule in enumerate(rules):
                for j, text in enumerate(_variants(rule)):
                    rel = "/".join(x for x in (SCOPE, d, f"planted-{i:02d}-{j}.json") if x)
                    _write(tmp, rel, '{"note": "' + text.replace('"', "'") + '"}\n' if rule.kind != "regex"
                           else text + "\n")
                    planted[rel] = rule
        _write(tmp, f"{SCOPE}/untracked-all-words.txt", "\n".join(r.example for r in rules) + "\n")
        _git(tmp, "add", *planted)
        hits = run(tmp, None, rules)
        missed = [f"漏抓 {rel}({rule.word})" for rel, rule in planted.items()
                  if not any(h.startswith(rel + ":") and f" {rule.word} " in h for h in hits)]
        checks.append((f"每个目录({len(dirs)} 个)× 每个硬禁词({len(rules)} 条)植入全被抓", missed))
        untracked = [h for h in hits if "untracked-all-words" in h]
        checks.append(("未跟踪文件不被扫", untracked))
        stray = [h for h in hits if not any(h.startswith(rel + ":") for rel in planted)]
        checks.append(("植入以外零命中", stray))
        root_hits = run(None, os.path.join(tmp, SCOPE), rules)
        checks.append(("--root 模式(给导出的副本用)扫到未跟踪文件",
                       [] if any("untracked-all-words" in h for h in root_hits) else ["没扫到"]))
    failed = 0
    for name, probs in checks:
        print(f"{'ok  ' if not probs else 'FAIL'} [16:SEP-1.9] {name}")
        for p in probs[:20]:
            print(f"     {p}")
        failed += bool(probs)
    print(f"self-test: {len(checks) - failed} passed, {failed} failed, 0 skipped")
    return 1 if failed else 0


def _variants(rule: Rule) -> list[str]:
    """植入样本:原样;不区分大小写的英文词再加一个大小写翻转的变体。"""
    out = [f"前缀 {rule.example} 后缀"]
    if rule.kind == "literal-ci" and rule.word.swapcase() != rule.word:
        out.append(f"x{rule.word.swapcase()}x")
    return out


def _write(base: str, rel: str, text: str) -> None:
    path = os.path.join(base, *rel.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def _git(repo: str, *args: str) -> None:
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@example.com", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, env=env)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="共用协议样例的中立性扫描(16:SEP-1.9)")
    ap.add_argument("--repo", default=os.path.dirname(HERE), help="仓库根目录(缺省为本脚本所在仓库)")
    ap.add_argument("--root", default=None, help="改为递归扫这个目录(导出的副本);不经 git")
    ap.add_argument("--words", default=WORDS, help="词表路径")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    try:
        rules = load_rules(args.words)
        if args.self_test:
            return self_test(os.path.abspath(args.repo), rules)
        if args.root is not None and not os.path.isdir(args.root):
            raise UsageError(f"目录不存在: {args.root}")
        return report(run(os.path.abspath(args.repo), args.root, rules))
    except UsageError as exc:
        print(f"check_contract_neutrality: {exc}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as exc:
        print(f"check_contract_neutrality: git 失败: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
