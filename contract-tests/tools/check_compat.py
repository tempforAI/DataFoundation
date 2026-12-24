#!/usr/bin/env python3
"""只加不改检查(只用 Python 标准库)。

职责:同一 MAJOR 内,新样例相对旧样例只许「新增文件、新增标为可选的键、枚举数组追加取值」;删文件、删键、
改键名、改类型、改值、占位符收紧、错误码对应的 HTTP 状态改变、删用例、改用例的协议字段一律报错。
MAJOR 不同不比。规则出处见 ../README.md「只加不改」。

用法:
  check_compat.py OLD NEW          比两个样例集根目录(各自带 VERSION 与 cases.json)
  check_compat.py [--git-ref REF]  比 git 里 REF(缺省 HEAD)的样例集与工作区的样例集,并做 --tree 检查
  check_compat.py --tree           同一样例集里相邻 MINOR 目录(v1.0 → v1.1 …)逐个样例比
  check_compat.py --self-test      自测:删字段、改类型、收紧占位符必须报错;加可选字段必须通过

退出码:0 通过(含 MAJOR 不同而跳过);1 有不兼容改动;2 用法或环境错误。
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # 与 validate.py 一致:不在样例集里留字节码

import argparse  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
import tarfile  # noqa: E402
import tempfile  # noqa: E402
from typing import Any  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import matcher as M  # noqa: E402
import validate as V  # noqa: E402

# 用例里决定「报文长什么样、谁怎么判」的字段;改了就是改协议。doc、note、context、values、group、phase 只是说明
# 或测试驱动数据,可以改。optional 单独处理:只许增加。
CONTRACT_FIELDS = ("direction", "endpoint", "http_status", "headers", "producer", "consumer", "kind", "since",
                   "strict_request", "strict_reject_code", "expect_reject", "reject_code", "reject_detail",
                   "unordered", "no_inject", "generated")
_VDIR = re.compile(r"^v([1-9][0-9]*)\.([0-9]+)$")


class SampleSet:
    """一个样例集根目录:VERSION、cases.json、样例文件,以及「文件 → 引用它的用例」。"""

    def __init__(self, root: str) -> None:
        self.root = root
        self.version = V.read_version(root)
        self.cases = {c["id"]: c for c in V.load_cases(root)["cases"]}
        self.by_file: dict[str, dict[str, Any]] = {}
        for case in self.cases.values():
            for rel in case["files"]:
                self.by_file[rel] = case

    def major(self) -> int:
        return int(self.version.split(".")[0])

    def sample(self, rel: str) -> Any:
        return M.load_file(os.path.join(self.root, rel))


def _version_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split("."))


# ---------------------------------------------------------------- 样例比较


def _kind(value: Any) -> str:
    """值的 JSON 类型;占位符按它代表的类型算(`{{int}}` 是数,其余是字符串,`{{any}}` 是任意)。"""
    name = M.whole_placeholder(value)
    if name == "any":
        return "any"
    if name == "int":
        return "number"
    if name is not None or isinstance(value, str):
        return "string"
    if isinstance(value, bool):
        return "bool"
    if value is None:
        return "null"
    if M.is_number(value):
        return "number"
    return "object" if isinstance(value, dict) else "array"


def _scalar_list(value: Any) -> bool:
    return isinstance(value, list) and all(not isinstance(v, (dict, list)) for v in value)


def _is_subsequence(old: list[Any], new: list[Any]) -> bool:
    it = iter(new)
    return all(any(M.scalar_equal(o, n) and _kind(o) == _kind(n) and M.whole_placeholder(o) == M.whole_placeholder(n)
                   for n in it) for o in old)


def compare_values(old: Any, new: Any, path: str, optional: list[str], out: list[str]) -> None:
    """逐层比旧样例与新样例,把不兼容之处写进 out(带 JSON Pointer)。"""
    ko, kn = _kind(old), _kind(new)
    if ko != kn:
        out.append(f"{path or '/'}: 改了类型({ko} → {kn})")
        return
    if isinstance(old, dict):
        for key in old:
            if key not in new:
                out.append(f"{M.ptr_join(path, key)}: 删了键(或改了键名)")
            else:
                compare_values(old[key], new[key], M.ptr_join(path, key), optional, out)
        for key in new:
            child = M.ptr_join(path, key)
            if key not in old and not any(M.pattern_matches(p, child) for p in optional):
                out.append(f"{child}: 新增的键没有在 cases.json 的 optional 里标为可选")
        return
    if isinstance(old, list):
        _compare_lists(old, new, path, optional, out)
        return
    _compare_scalars(old, new, path, out)


def _compare_lists(old: list[Any], new: list[Any], path: str, optional: list[str], out: list[str]) -> None:
    if len(old) == len(new):
        for i, (o, n) in enumerate(zip(old, new, strict=True)):
            compare_values(o, n, M.ptr_join(path, i), optional, out)
        return
    # 只有标量数组(枚举取值列表)许追加,且旧取值按原顺序保留;对象数组长度变化视为改结构。
    if _scalar_list(old) and _scalar_list(new) and len(new) > len(old) and _is_subsequence(old, new):
        return
    out.append(f"{path or '/'}: 数组被删项或改结构(只许标量枚举数组追加取值)")


def _compare_scalars(old: Any, new: Any, path: str, out: list[str]) -> None:
    po, pn = M.whole_placeholder(old), M.whole_placeholder(new)
    if po is not None or (isinstance(old, str) and M.placeholder_names(old)):
        if old != new:
            out.append(f"{path or '/'}: 占位符收紧或改动({old!r} → {new!r})")
        return
    if pn is not None or not M.scalar_equal(old, new):
        out.append(f"{path or '/'}: 改了值({M.dumps(old)} → {M.dumps(new)})")


# ---------------------------------------------------------------- 用例比较


def compare_cases(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    out = []
    for field in CONTRACT_FIELDS:
        if M.dumps(old.get(field)) != M.dumps(new.get(field)):
            what = "错误码对应的 HTTP 状态改变" if field == "http_status" else f"改了 {field}"
            out.append(f"{old['id']}: {what}({M.dumps(old.get(field))} → {M.dumps(new.get(field))})")
    lost = sorted(set(old.get("optional", [])) - set(new.get("optional", [])))
    if lost:
        out.append(f"{old['id']}: optional 里删了 {lost}(可选键不能变回必有)")
    return out


def compare_sets(old: SampleSet, new: SampleSet) -> tuple[bool, list[str]]:
    """比两个样例集;返回 (是否比了, 问题)。MAJOR 不同时不比。"""
    if old.major() != new.major():
        return False, []
    out: list[str] = []
    if _version_tuple(new.version) < _version_tuple(old.version):
        out.append(f"VERSION 倒退: {old.version} → {new.version}")
    for cid, case in old.cases.items():
        if cid not in new.cases:
            out.append(f"{cid}: 用例被删")
            continue
        out += compare_cases(case, new.cases[cid])
    for rel, case in old.by_file.items():
        out += _compare_file(old, rel, new, rel)
    changed = _manifest_of(old.root) != _manifest_of(new.root)
    if changed and new.version == old.version:
        out.append(f"样例集有改动但 VERSION 没升(仍是 {new.version});只改样例时 PATCH 加一")
    return True, out


def _compare_file(old: SampleSet, old_rel: str, new: SampleSet, new_rel: str) -> list[str]:
    if not os.path.exists(os.path.join(new.root, new_rel)):
        return [f"{new_rel}: 文件被删(或改名)"]
    case = new.by_file.get(new_rel)
    optional = case.get("optional", []) if case else []
    probs: list[str] = []
    compare_values(old.sample(old_rel), new.sample(new_rel), "", optional, probs)
    return [f"{new_rel} {p}" for p in probs]


def _manifest_of(root: str) -> str:
    return V.manifest_text(root)


def compare_tree(sset: SampleSet) -> list[str]:
    """同一样例集内相邻 MINOR 目录逐个样例比(v1.0 → v1.1 …);新目录必须有旧目录的全部文件。"""
    dirs: dict[int, list[tuple[int, str]]] = {}
    for name in sorted(os.listdir(sset.root)):
        m = _VDIR.match(name)
        if m and os.path.isdir(os.path.join(sset.root, name)):
            dirs.setdefault(int(m.group(1)), []).append((int(m.group(2)), name))
    out: list[str] = []
    for versions in dirs.values():
        versions.sort()
        for (_, a), (_, b) in zip(versions, versions[1:]):
            for rel in sorted(r for r in sset.by_file if r.startswith(a + "/")):
                twin = b + rel[len(a):]
                out += _compare_file(sset, rel, sset, twin)
                if twin in sset.by_file:
                    out += [f"{a}→{b} {p}" for p in compare_cases(sset.by_file[rel], sset.by_file[twin])
                            if "改了 since" not in p]
    return out


# ---------------------------------------------------------------- git


def snapshot_from_git(root: str, ref: str, dest: str) -> str | None:
    """把 git 里 ref 的样例集导出到 dest;ref 里没有样例集时返回 None。只读本地仓库,不联网。"""
    top = subprocess.run(["git", "-C", root, "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                         check=True).stdout.strip()
    rel = os.path.relpath(os.path.realpath(root), os.path.realpath(top)).replace(os.sep, "/")
    # 先解析为明确存在的提交,再查树。引用无效或 git 读树失败都不是「首版」。
    commit = subprocess.run(["git", "-C", top, "rev-parse", "--verify", "--end-of-options",
                             f"{ref}^{{commit}}"], capture_output=True, text=True,
                            check=True).stdout.strip()
    probe = subprocess.run(["git", "-C", top, "ls-tree", "--full-tree", commit, "--", f"{rel}/VERSION"],
                           capture_output=True, check=True)
    if not probe.stdout:
        return None
    data = subprocess.run(["git", "-C", top, "archive", "--format=tar", commit, rel], capture_output=True,
                          check=True).stdout
    tar_path = os.path.join(dest, "snapshot.tar")
    with open(tar_path, "wb") as fh:
        fh.write(data)
    with tarfile.open(tar_path) as tf:
        # 归档来自本机仓库自己的提交;有 data 过滤器(3.12+、3.11.4+)时仍用它挡住越界路径
        extra = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
        tf.extractall(os.path.join(dest, "x"), **extra)
    return os.path.join(dest, "x", rel)


def check_git(root: str, ref: str) -> tuple[str, list[str]]:
    with tempfile.TemporaryDirectory() as tmp:
        try:
            old_root = snapshot_from_git(root, ref, tmp)
        except (OSError, subprocess.CalledProcessError) as exc:
            raise SystemExit(f"check_compat: 读不了 git 里的 {ref}: {exc}") from None
        if old_root is None:
            return f"{ref} 里还没有样例集,无可比较(首版)", []
        compared, probs = compare_sets(SampleSet(old_root), SampleSet(root))
        if not compared:
            return f"{ref} 与工作区的 MAJOR 不同,不比", []
        return f"{ref} → 工作区", probs


# ---------------------------------------------------------------- 自测


def self_test(root: str) -> int:
    """在临时副本上造改动,断言每种不兼容改动被抓到、每种允许的改动通过。"""
    results = [_selftest_case(root, *spec) for spec in _SELFTEST_SPECS]
    results.append(_selftest_tree(root))
    results.append(_selftest_git(root))
    failed = 0
    for req, name, ok, detail in results:
        print(f"{'ok  ' if ok else 'FAIL'} [{req}] {name}")
        if not ok:
            for line in detail[:20]:
                print(f"     {line}")
        failed += not ok
    print(f"self-test: {len(results) - failed} passed, {failed} failed, 0 skipped")
    return 1 if failed else 0


def _bump(r: str, version: str) -> None:
    with open(os.path.join(r, "VERSION"), "w", encoding="utf-8", newline="\n") as fh:
        fh.write(version + "\n")


def _edit_sample(r: str, rel: str, fn: Any) -> None:
    doc = M.load_file(os.path.join(r, rel))
    fn(doc)
    _write_json(os.path.join(r, rel), doc)


def _edit_cases(r: str, fn: Any) -> None:
    doc = M.load_file(os.path.join(r, "cases.json"))
    fn({c["id"]: c for c in doc["cases"]}, doc)
    _write_json(os.path.join(r, "cases.json"), doc)


def _write_json(path: str, doc: Any) -> None:
    import json

    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(M.to_plain(doc), ensure_ascii=False, indent=2) + "\n")


_HEALTH = "v1.0/health/health-ok.json"
_PAIR = "v1.0/registry/pair-result-201.json"
_MANI = "v1.0/registry/manifest-sample.json"


def _add_optional(r: str) -> None:
    _edit_sample(r, _HEALTH, lambda d: d.update(uptime_seconds="{{int}}"))
    _edit_cases(r, lambda cs, _: cs["health.ok"].setdefault("optional", []).append("/uptime_seconds"))


def _bad_status(r: str) -> None:
    _edit_cases(r, lambda cs, _: cs["registry.pair.error.extension_key_taken"].update(http_status=400))


def _drop_case(r: str) -> None:
    _edit_cases(r, lambda cs, doc: doc.update(cases=[c for c in doc["cases"] if c["id"] != "health.degraded"]))


# (要求编号, 名字, 改动, 新 VERSION, 期望通过);新 VERSION 相对样例集当前版本取:
# next = PATCH 加一,same = 不变,major = MAJOR 加一。不写死版本号,样例集每次升 PATCH 后自测照样成立。
_SELFTEST_SPECS: list[tuple[str, str, Any, str, bool]] = [
    ("17:17-06", "删字段 → 报错", lambda r: _edit_sample(r, _HEALTH, lambda d: d.pop("time")), "next", False),
    ("17:17-06", "改类型 → 报错", lambda r: _edit_sample(r, _HEALTH, lambda d: d.update(time=0)), "next", False),
    ("17:17-06", "收紧占位符 → 报错",
     lambda r: _edit_sample(r, _HEALTH, lambda d: d.update(version="0.3.0")), "next", False),
    ("17:17-06", "加可选字段 → 通过", _add_optional, "next", True),
    ("17:17-06", "加未标可选的字段 → 报错",
     lambda r: _edit_sample(r, _HEALTH, lambda d: d.update(uptime_seconds="{{int}}")), "next", False),
    ("17:17-06", "改键名 → 报错",
     lambda r: _edit_sample(r, _HEALTH, lambda d: d.update(timestamp=d.pop("time"))), "next", False),
    ("17:17-06", "枚举数组追加取值 → 通过",
     lambda r: _edit_sample(r, _MANI, lambda d: d["scopes"].append("notify.send")), "next", True),
    ("17:17-06", "枚举数组删取值 → 报错",
     lambda r: _edit_sample(r, _MANI, lambda d: d["scopes"].remove("app.menu")), "next", False),
    ("17:17-06", "错误码的 HTTP 状态改变 → 报错", _bad_status, "next", False),
    ("17:17-06", "删用例 → 报错", _drop_case, "next", False),
    ("17:17-06", "删文件 → 报错", lambda r: os.remove(os.path.join(r, _PAIR)), "next", False),
    ("17:17-06", "有改动但 VERSION 没升 → 报错", _add_optional, "same", False),
    ("17:17-06", "无改动 → 通过", lambda r: None, "same", True),
    ("17:17-06", "MAJOR 不同 → 不比、通过", lambda r: _edit_sample(r, _HEALTH, lambda d: d.pop("time")), "major", True),
]


def _derive(base: str, how: str) -> str:
    """自测用的新版本号:相对当前 VERSION 推算(见 _SELFTEST_SPECS 的说明)。"""
    major, minor, patch = (int(x) for x in base.split("."))
    return {"next": f"{major}.{minor}.{patch + 1}", "same": base, "major": f"{major + 1}.0.0"}[how]


def _selftest_case(root: str, req: str, name: str, mutate: Any, version: str, want_ok: bool) -> tuple:
    with tempfile.TemporaryDirectory() as tmp:
        new = os.path.join(tmp, "new")
        shutil.copytree(root, new, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        mutate(new)
        _bump(new, _derive(V.read_version(root), version))
        _, probs = compare_sets(SampleSet(root), SampleSet(new))
    return req, name, (not probs) == want_ok, probs or ["没有报出问题"]


def _selftest_tree(root: str) -> tuple:
    """新 MINOR 目录:复制 v1.0 为 v1.1 并删一个键,--tree 必须报出;只加可选键则通过。"""
    problems: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        for drop, want_ok in ((False, True), (True, False)):
            work = os.path.join(tmp, f"t{int(drop)}")
            shutil.copytree(root, work, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            shutil.copytree(os.path.join(work, "v1.0"), os.path.join(work, "v1.1"))

            def add_cases(cs: dict[str, Any], doc: dict[str, Any]) -> None:
                for case in list(doc["cases"]):
                    twin = dict(case, id=case["id"] + "@1.1", since="1.1",
                                files=[f.replace("v1.0/", "v1.1/", 1) for f in case["files"]])
                    doc["cases"].append(twin)

            _edit_cases(work, add_cases)
            _edit_sample(work, "v1.1/health/health-ok.json",
                         (lambda d: d.pop("time")) if drop else (lambda d: None))
            probs = compare_tree(SampleSet(work))
            if (not probs) != want_ok:
                problems.append(f"drop={drop}: 期望 {'通过' if want_ok else '报错'},得到 {probs[:3]}")
    return "17:17-06", "相邻 MINOR 目录比较(--tree)", not problems, problems


def _selftest_git(root: str) -> tuple:
    """git 模式:临时仓库里提交样例集,工作区删一个键,check_git 必须报出;不改则通过。"""
    if shutil.which("git") is None:
        return "17:17-06", "git 模式(本机没有 git,无法自测)", False, ["找不到 git"]
    problems: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        repo = os.path.join(tmp, "repo")
        dest = os.path.join(repo, "samples")
        shutil.copytree(root, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@example.com", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        for cmd in (["init", "-q"],
                    ["commit", "-q", "--allow-empty", "-m", "before samples", "--no-gpg-sign"],
                    ["add", "-A"], ["commit", "-q", "-m", "s", "--no-gpg-sign"]):
            subprocess.run(["git", "-C", repo, *cmd], check=True, env=env, capture_output=True)
        label, first = check_git(dest, "HEAD^")
        if first or "无可比较(首版)" not in label:
            problems.append(f"有效提交无样例集却未被认作首版: {label}, {first[:3]}")
        try:
            check_git(dest, "definitely-not-a-ref")
        except SystemExit:
            pass
        else:
            problems.append("不存在的 git 引用没有报错(不能认作首版)")
        _, clean = check_git(dest, "HEAD")
        if clean:
            problems.append(f"未改动却报错: {clean[:3]}")
        _edit_sample(dest, _HEALTH, lambda d: d.pop("time"))
        _bump(dest, _derive(V.read_version(root), "next"))
        _, dirty = check_git(dest, "HEAD")
        if not dirty:
            problems.append("删键没有被报出")
    return "17:17-06", "git 模式(上一提交 → 工作区)", not problems, problems


# ---------------------------------------------------------------- 命令行


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="协议样例只加不改检查")
    ap.add_argument("old", nargs="?", help="旧样例集根目录")
    ap.add_argument("new", nargs="?", help="新样例集根目录")
    ap.add_argument("--root", default=V.DEFAULT_ROOT, help="git 与 --tree 模式下的样例集根目录")
    ap.add_argument("--git-ref", default=None, help="与 git 里这个引用比较(缺省 HEAD)")
    ap.add_argument("--tree", action="store_true", help="只做相邻 MINOR 目录比较")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    root = os.path.abspath(args.root)
    if args.self_test:
        return self_test(root)
    if (args.old is None) != (args.new is None):
        ap.error("OLD 与 NEW 要么都给,要么都不给")
    try:
        return _run(args, root)
    except (OSError, ValueError) as exc:
        print(f"check_compat: {exc}", file=sys.stderr)
        return 2


def _run(args: argparse.Namespace, root: str) -> int:
    reports: list[tuple[str, list[str]]] = []
    if args.old is not None:
        compared, probs = compare_sets(SampleSet(os.path.abspath(args.old)), SampleSet(os.path.abspath(args.new)))
        reports.append(("OLD → NEW" if compared else "MAJOR 不同,不比", probs))
    else:
        if not args.tree:
            reports.append(check_git(root, args.git_ref or "HEAD"))
        reports.append(("相邻 MINOR 目录", compare_tree(SampleSet(root))))
    total = 0
    for label, probs in reports:
        for p in probs:
            print(f"INCOMPATIBLE {p}")
        print(f"check_compat [{label}]: {len(probs)} problem(s)")
        total += len(probs)
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())
