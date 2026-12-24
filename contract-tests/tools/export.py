#!/usr/bin/env python3
"""把协议样例集导出成一份副本(只用 Python 标准库)。

职责:先校验本样例集(结构检查 + 摘要清单),再把清单里的文件原样复制到 --dest,最后在副本上重算摘要清单。
副本只含样例集自身的文件(README、VERSION、MANIFEST.sha256、cases.json、样例、tools/),不带来源仓库的地址、
名字或提交号;副本使用方只凭 VERSION 与 MANIFEST.sha256 判断它是哪一版、有没有被改过。

用法:
  export.py --dest DIR [--replace]   DIR 不存在或为空时直接导出;DIR 是上一次导出的副本时加 --replace 覆盖
  export.py --self-test              导出到临时目录,逐个文件改一个字节,副本的摘要清单校验必须失败

退出码:0 成功;1 校验失败;2 用法错误。
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import validate as V  # noqa: E402


def _listed(root: str) -> list[str]:
    """摘要清单列出的文件 + 清单本身;导出只认清单,不认目录里临时多出来的东西。"""
    with open(os.path.join(root, V.MANIFEST), encoding="utf-8") as fh:
        rels = [line.partition("  ")[2] for line in fh.read().splitlines() if line.strip()]
    return sorted(rels) + [V.MANIFEST]


def _looks_like_copy(dest: str) -> bool:
    """dest 是否像上一次导出的副本:有 VERSION 与摘要清单,且没有样例集以外的文件(防止误删别的目录)。"""
    files = V.set_files(dest)
    return (V.MANIFEST in files and "VERSION" in files
            and all(V.ALLOWED_FILES.match(f) for f in files))


def export(src: str, dest: str, replace: bool) -> list[str]:
    """导出;返回问题列表(空即成功)。"""
    probs = V.lint(src) + V.manifest_problems(src)
    if probs:
        return ["来源样例集没通过校验,不导出:"] + probs
    if os.path.exists(dest) and os.listdir(dest):
        if not replace:
            return [f"{dest} 不是空目录;是上一次导出的副本时加 --replace"]
        if not _looks_like_copy(dest):
            return [f"{dest} 不像样例集副本(缺 VERSION/摘要清单,或有其他文件),拒绝覆盖"]
        shutil.rmtree(dest)
    os.makedirs(dest, exist_ok=True)
    for rel in _listed(src):
        target = os.path.join(dest, *rel.split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copyfile(os.path.join(src, *rel.split("/")), target)
    return V.manifest_problems(dest)


def _neutrality(dest: str) -> tuple[str, int]:
    """副本上跑中立性扫描(扫描器在来源仓库的 scripts/ 下,副本里没有它;找不到时如实报告未跑)。"""
    scanner = os.path.normpath(os.path.join(HERE, "..", "..", "scripts", "check_contract_neutrality.py"))
    if not os.path.exists(scanner):
        return "中立性扫描:本目录旁没有扫描器,未跑", 0
    proc = subprocess.run([sys.executable, scanner, "--root", dest], capture_output=True, text=True)
    return proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else "中立性扫描无输出", proc.returncode


# ---------------------------------------------------------------- 自测


def self_test(src: str) -> int:
    results: list[tuple[str, str, list[str]]] = []
    with tempfile.TemporaryDirectory() as tmp:
        dest = os.path.join(tmp, "copy")
        results.append(("17:17-07", "导出成功且副本的摘要清单校验通过", export(src, dest, False)))
        results.append(("17:17-07", "副本里任一文件改一个字节,摘要清单校验失败", _flip_each(dest)))
        results.append(("17:17-07", "副本不含来源仓库的地址、名字与本机路径", _no_origin(src, dest)))
        results.append(("17:17-07", "非空目录不加 --replace 拒绝导出;加了则覆盖成功", _replace_rules(src, tmp)))
    failed = 0
    for req, name, probs in results:
        print(f"{'ok  ' if not probs else 'FAIL'} [{req}] {name}")
        for p in probs[:20]:
            print(f"     {p}")
        failed += bool(probs)
    print(f"self-test: {len(results) - failed} passed, {failed} failed, 0 skipped")
    return 1 if failed else 0


def _flip_each(dest: str) -> list[str]:
    out = []
    for rel in V.set_files(dest):
        path = os.path.join(dest, *rel.split("/"))
        with open(path, "rb") as fh:
            data = fh.read()
        # MANIFEST.sha256 自己改一个字节等于改了某个文件的期望摘要,同样必须报出
        flipped = bytes([data[0] ^ 0x01]) + data[1:] if data else b"x"
        with open(path, "wb") as fh:
            fh.write(flipped)
        if not V.manifest_problems(dest):
            out.append(f"改了 {rel} 的一个字节却没有报出")
        with open(path, "wb") as fh:
            fh.write(data)
    if V.manifest_problems(dest):
        out.append("还原后摘要清单仍不一致")
    return out


def _no_origin(src: str, dest: str) -> list[str]:
    """副本里不能出现来源仓库的远端地址、目录名或本机绝对路径;也不能带 git 元数据。"""
    needles = {os.path.abspath(src), os.path.dirname(os.path.abspath(src))}
    top = subprocess.run(["git", "-C", src, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if top.returncode == 0 and top.stdout.strip():
        needles.add(top.stdout.strip())
    remotes = subprocess.run(["git", "-C", src, "remote", "-v"], capture_output=True, text=True)
    needles.update(line.split()[1] for line in remotes.stdout.splitlines() if len(line.split()) > 1)
    out = []
    for base, dirs, files in os.walk(dest):
        out += [f"副本里有 {d}" for d in dirs if d.startswith(".")]
        for name in files:
            with open(os.path.join(base, name), encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            out += [f"{name} 含来源路径或地址 {n!r}" for n in sorted(needles) if n and n in text]
    word, code = _neutrality(dest)
    if code != 0:
        out.append(f"中立性扫描不通过: {word}")
    return out


def _replace_rules(src: str, tmp: str) -> list[str]:
    out = []
    dest = os.path.join(tmp, "again")
    export(src, dest, False)
    if not export(src, dest, False):
        out.append("非空目录不加 --replace 竟然导出了")
    if export(src, dest, True):
        out.append("加 --replace 覆盖上一次的副本失败")
    other = os.path.join(tmp, "other")
    os.makedirs(other)
    with open(os.path.join(other, "notes.txt"), "w", encoding="utf-8") as fh:
        fh.write("x\n")
    if not export(src, other, True):
        out.append("不像副本的目录竟然被 --replace 覆盖了")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="导出协议样例集副本")
    ap.add_argument("--dest", help="副本目录")
    ap.add_argument("--replace", action="store_true", help="dest 是上一次导出的副本时覆盖它")
    ap.add_argument("--root", default=V.DEFAULT_ROOT, help="来源样例集根目录(缺省为本工具所在样例集)")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    src = os.path.abspath(args.root)
    if args.self_test:
        return self_test(src)
    if not args.dest:
        ap.error("要给 --dest")
    dest = os.path.abspath(args.dest)
    if os.path.commonpath([src, dest]) == src:
        ap.error("--dest 不能在样例集目录里面")
    probs = export(src, dest, args.replace)
    for p in probs:
        print(p)
    if probs:
        return 1
    word, code = _neutrality(dest)
    print(word)
    print(f"已导出样例集 {V.read_version(src)},{len(_listed(src))} 个文件 → {dest}")
    return 1 if code else 0


if __name__ == "__main__":
    sys.exit(main())
