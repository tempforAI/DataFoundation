#!/usr/bin/env python3
"""协议样例集的运行器与检查工具(只用 Python 标准库)。

职责:对样例集做结构检查(lint)、摘要清单校验与重写、单个报文比较、样例实例化,以及按「生产方 / 消费方」
两种身份驱动一方的测试替身跑全部用例(run);`--self-test` 跑匹配器自测向量与全套自检。匹配规则的实现在
同目录 matcher.py;规则说明见 ../README.md。两个仓库都用它:扩展一侧直接读样例集,主程序一侧读导出副本。

退出码:0 通过;1 有失败;2 用法或环境错误。
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # 副本目录里不留 __pycache__,摘要清单只认样例集自己的文件

import argparse  # noqa: E402
import hashlib  # noqa: E402
import importlib.util  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
from typing import Any  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import matcher as M  # noqa: E402

DEFAULT_ROOT = os.path.dirname(HERE)
SIDES = ("zens", "extension")
REQUIRED_KEYS = ("id", "files", "direction", "endpoint", "http_status", "headers", "producer", "consumer",
                 "since", "phase", "strict_request", "generated", "expect_reject")
OPTIONAL_KEYS = {"group": None, "doc": None, "kind": "body", "reject_code": None, "reject_detail": None,
                 "strict_reject_code": None, "unordered": [], "optional": [], "no_inject": [], "values": {},
                 "context": {}, "note": None}
DIRECTIONS = ("extension->zens", "zens->extension", "browser")
KINDS = ("body", "query", "jose", "claims", "headers")
GROUPS = ("registry", "identity", "open-read", "record-upsert", "mcp", "actions", "health", "errors", "headers",
          "notify", "events")
ALLOWED_FILES = re.compile(r"^(README\.md|VERSION|MANIFEST\.sha256|cases\.json|tools/[a-z_]+\.py|"
                           r"tools/matcher-vectors\.json|v[1-9][0-9]*\.[0-9]+/[a-z-]+/[a-z0-9_.-]+\.json)$")
MANIFEST = "MANIFEST.sha256"
_PEM = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")


# ---------------------------------------------------------------- 样例集


def set_files(root: str) -> list[str]:
    """样例集里的全部文件(相对路径,正斜杠,排序);不含缓存目录与字节码。"""
    out = []
    for base, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__" and not d.startswith("."))
        for name in files:
            if name.endswith(".pyc") or name.startswith("."):
                continue
            out.append(os.path.relpath(os.path.join(base, name), root).replace(os.sep, "/"))
    return sorted(out)


def load_cases(root: str) -> dict[str, Any]:
    doc = M.load_file(os.path.join(root, "cases.json"))
    for case in doc.get("cases", []):
        for key, default in OPTIONAL_KEYS.items():
            case.setdefault(key, json.loads(json.dumps(default)))
    return doc


def read_version(root: str) -> str:
    with open(os.path.join(root, "VERSION"), encoding="utf-8") as fh:
        return fh.read().strip()


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def manifest_text(root: str) -> str:
    lines = [f"{sha256_file(os.path.join(root, rel))}  {rel}" for rel in set_files(root) if rel != MANIFEST]
    return "\n".join(lines) + "\n"


def manifest_problems(root: str) -> list[str]:
    """重算摘要清单并与提交的比较;任一文件字节变化、增删文件都会报出。"""
    path = os.path.join(root, MANIFEST)
    if not os.path.exists(path):
        return [f"缺少 {MANIFEST}"]
    with open(path, encoding="utf-8") as fh:
        want = _parse_manifest(fh.read())
    have = _parse_manifest(manifest_text(root))
    probs = [f"摘要不符: {rel}" for rel in sorted(set(want) & set(have)) if want[rel] != have[rel]]
    probs += [f"清单里有但文件不存在: {rel}" for rel in sorted(set(want) - set(have))]
    probs += [f"文件不在清单里: {rel}" for rel in sorted(set(have) - set(want))]
    return probs


def _parse_manifest(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        if line.strip():
            digest, _, rel = line.partition("  ")
            out[rel] = digest
    return out


# ---------------------------------------------------------------- lint


def lint(root: str) -> list[str]:
    """样例集结构检查:文件白名单、用例字段、文件引用、占位符、路径、请求头正则、无私钥与签好的令牌。"""
    probs: list[str] = []
    files = set_files(root)
    probs += [f"不允许的文件(只放样例与校验工具): {f}" for f in files if not ALLOWED_FILES.match(f)]
    try:
        version = read_version(root)
        doc = load_cases(root)
    except (OSError, ValueError) as exc:
        return probs + [f"读不了 VERSION 或 cases.json: {exc}"]
    if not re.fullmatch(r"[1-9][0-9]*\.[0-9]+\.[0-9]+", version):
        probs.append(f"VERSION 格式不对: {version!r}")
    protocol = ".".join(version.split(".")[:2])
    if doc.get("protocol") != protocol:
        probs.append(f"cases.json 的 protocol {doc.get('protocol')!r} 与 VERSION 前两位 {protocol!r} 不一致")
    samples = sorted(f for f in files if re.match(r"^v[0-9]+\.[0-9]+/", f))
    probs += _lint_samples(root, samples)
    referenced: set[str] = set()
    ids: set[str] = set()
    for case in doc.get("cases", []):
        cid = case.get("id", "?")
        if cid in ids:
            probs.append(f"{cid}: 用例 id 重复")
        ids.add(cid)
        probs += [f"{cid}: {p}" for p in lint_case(root, case)]
        referenced.update(case.get("files", []))
    probs += [f"样例文件没有任何用例引用: {f}" for f in samples if f not in referenced]
    return probs


def _lint_samples(root: str, samples: list[str]) -> list[str]:
    probs = []
    for rel in samples:
        try:
            doc = M.load_file(os.path.join(root, rel))
        except (OSError, ValueError) as exc:
            probs.append(f"{rel}: 不是合法 JSON: {exc}")
            continue
        probs += [f"{rel}: {p}" for p in _scan_secrets(doc, "")]
        probs += [f"{rel}: {p}" for p in _scan_placeholders(doc, "")]
    return probs


def _scan_secrets(value: Any, path: str) -> list[str]:
    """样例里不许有私钥与签好的令牌(17 §4.1):JWK 带私钥分量 d、PEM 私钥、字面量形式的三段令牌。"""
    out = []
    if isinstance(value, dict):
        if "kty" in value and "d" in value:
            out.append(f"{path}: JWK 带私钥分量 d")
        for k, v in value.items():
            out += _scan_secrets(v, M.ptr_join(path, k))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            out += _scan_secrets(v, M.ptr_join(path, i))
    elif isinstance(value, str):
        if _PEM.search(value):
            out.append(f"{path}: 含 PEM 私钥")
        if not M.placeholder_names(value) and re.search(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", value):
            out.append(f"{path}: 含字面量令牌(令牌类样例只给 JOSE 头与载荷,令牌值用占位符)")
    return out


def _scan_placeholders(value: Any, path: str) -> list[str]:
    out = []
    if isinstance(value, dict):
        for k, v in value.items():
            out += _scan_placeholders(v, M.ptr_join(path, k))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            out += _scan_placeholders(v, M.ptr_join(path, i))
    elif isinstance(value, str) and "{{" in value:
        try:
            if M.whole_placeholder(value) is None:
                M.template_regex(value)
        except M.SampleError as exc:
            out.append(f"{path}: {exc}")
    return out


def lint_case(root: str, case: dict[str, Any]) -> list[str]:
    probs = [f"缺少字段 {k}" for k in REQUIRED_KEYS if k not in case]
    unknown = set(case) - set(REQUIRED_KEYS) - set(OPTIONAL_KEYS)
    probs += [f"未知字段 {k}" for k in sorted(unknown)]
    if probs:
        return probs
    probs += _lint_case_enums(case)
    for rel in case["files"]:
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            probs.append(f"文件不存在: {rel}")
            continue
        sample = M.load_file(path)
        probs += _lint_case_paths(case, sample, rel)
    return probs


def _lint_case_enums(case: dict[str, Any]) -> list[str]:
    p = []
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", str(case["id"])):
        p.append("id 只许小写字母、数字、点、下划线、连字符")
    if not isinstance(case["files"], list) or not case["files"]:
        p.append("files 须是非空数组")
    if case["direction"] not in DIRECTIONS:
        p.append(f"direction 取值 {DIRECTIONS}")
    if case["kind"] not in KINDS:
        p.append(f"kind 取值 {KINDS}")
    if case["group"] not in GROUPS:
        p.append(f"group 取值 {GROUPS}")
    if case["producer"] not in (*SIDES, "none") or case["consumer"] not in SIDES:
        p.append("producer 取 zens / extension / none,consumer 取 zens / extension")
    if case["producer"] == case["consumer"]:
        p.append("producer 与 consumer 不能是同一方")
    if case["http_status"] is not None and not M.is_int(case["http_status"]):
        p.append("http_status 须是整数或 null")
    if not isinstance(case["phase"], int) or not re.fullmatch(r"[1-9][0-9]*\.[0-9]+", str(case["since"])):
        p.append("phase 须是整数,since 须是协议版本 MAJOR.MINOR")
    for name, pat in case["headers"].items():
        err = M.check_regex(pat)
        if err:
            p.append(f"请求头 {name}: {err}")
    if case["expect_reject"] and (not case["reject_code"] or case["producer"] != "none"):
        p.append("expect_reject 用例须写 reject_code,且 producer 为 none(反例没有生产方)")
    if case["strict_request"] and not case["strict_reject_code"]:
        p.append("strict_request 用例须写 strict_reject_code")
    if case["generated"] is not None and case["generated"].get("type") not in ("pad", "repeat"):
        p.append("generated.type 取 pad / repeat")
    for key, val in (case["reject_detail"] or {}).items():
        if isinstance(val, (dict, list)):
            p.append(f"reject_detail.{key} 只许标量")
    return p


def _lint_case_paths(case: dict[str, Any], sample: Any, rel: str) -> list[str]:
    p = []
    for key in ("unordered", "optional", "no_inject"):
        for pattern in case[key]:
            try:
                hit = M.resolve(sample, pattern)
            except M.SampleError as exc:
                p.append(f"{rel} {key} {pattern}: {exc}")
                continue
            if not hit:
                p.append(f"{rel} {key} {pattern}: 路径在样例里不存在")
    for pointer, val in case["values"].items():
        hit = M.resolve(sample, pointer)
        if len(hit) != 1:
            p.append(f"{rel} values {pointer}: 须恰好命中一个位置")
        elif M.match(hit[0][1], val):
            p.append(f"{rel} values {pointer}: 给定的值不满足样例在该处的占位符")
    specs = dict(case["headers"])
    if case["kind"] == "headers":
        if not all(isinstance(v, str) for v in sample.values()):
            p.append(f"{rel}: headers 类样例的值须是正则字符串")
            return p
        specs.update(sample)
    examples = case["context"].get("header_examples", {})
    for name, err in [(n, M.check_regex(v)) for n, v in specs.items()]:
        if err:
            p.append(f"{rel} 请求头 {name}: {err}")
    bad = M.match_headers(specs, examples) if not any(M.check_regex(v) for v in specs.values()) else []
    p += [f"{rel} 请求头 {h}: context.header_examples 缺示例或示例不满足正则" for h in bad]
    return p


# ---------------------------------------------------------------- 生成与实例化


def sample_of(root: str, rel: str) -> Any:
    return M.load_file(os.path.join(root, rel))


def consumer_doc(root: str, case: dict[str, Any], rel: str) -> Any:
    """给消费方的报文:样例实例化(values 覆盖)后,按 generated 现生成超大或超量的变体。"""
    doc = M.instantiate(sample_of(root, rel), case["values"], salt=case["id"] + "|" + rel)
    gen = case["generated"]
    if gen is None:
        return doc
    if gen["type"] == "pad":
        # 加一个未知键把序列化体量撑过阈值,其余字段不动:只触发「体量」这一条规则(03 §3.2 第 1 条)。
        size = len(json.dumps(M.to_plain(doc), ensure_ascii=False).encode("utf-8"))
        doc[gen["key"]] = "a" * max(0, int(gen["min_bytes"]) - size + 1024)
        return doc
    target = M.resolve(doc, gen["pointer"])[0][1]
    first = target[0]
    target.clear()
    for i in range(1, int(gen["count"]) + 1):
        item = json.loads(json.dumps(M.to_plain(first)))
        item[gen["rename"]] = f"{gen['prefix']}{i:02d}"
        target.append(item)
    return doc


# ---------------------------------------------------------------- 运行器


def load_adapter(path: str) -> Any:
    spec = importlib.util.spec_from_file_location("contract_adapter", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"读不了适配器: {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def check_produced(root: str, case: dict[str, Any], rel: str, msg: dict[str, Any]) -> list[str]:
    """生产方:报文体严格匹配、状态码相等、必带的头匹配。"""
    sample = sample_of(root, rel)
    if case["kind"] == "headers":
        return [f"header {h}" for h in M.match_headers(sample, msg.get("headers") or {})]
    out = [f"body {p or '/'}" for p in M.match(sample, msg.get("body"), "producer", case["unordered"],
                                                case["optional"])]
    if case["http_status"] is not None and msg.get("status") != case["http_status"]:
        out.append(f"status {msg.get('status')} != {case['http_status']}")
    out += [f"header {h}" for h in M.match_headers(case["headers"], msg.get("headers") or {})]
    return out


def check_consumed(root: str, case: dict[str, Any], rel: str, consume: Any) -> list[str]:
    """消费方:原样、注入未知键、去掉可选键(有 optional 时)各喂一次,结论按 matcher.verdict_ok 判。"""
    headers = _header_examples(case)
    if case["kind"] == "headers":
        variants: list[tuple[str, Any]] = [("plain", None)]
    else:
        doc = consumer_doc(root, case, rel)
        variants = [("plain", doc), ("injected", M.inject_unknown(doc, case["no_inject"]))]
        if case["optional"]:
            variants.append(("plain", M.drop_paths(doc, case["optional"])))
    out = []
    for variant, body in variants:
        msg = {"status": case["http_status"], "headers": headers, "body": body}
        result = consume(case, rel, msg)
        if not M.verdict_ok(case, variant, result):
            out.append(f"{variant}: 结论不符,得到 {result}")
    return out


def run(root: str, side: str, adapter: Any, roles: tuple[str, ...], phase: int | None = None) -> dict[str, int]:
    """跑一方的全部用例;适配器缺某个函数或抛 NotImplementedError 记为「未覆盖」(闸门里视为失败)。"""
    counts = {"passed": 0, "failed": 0, "not_covered": 0}
    for case in load_cases(root)["cases"]:
        if phase is not None and case["phase"] > phase:
            continue
        for rel in case["files"]:
            for role in roles:
                if case[role] != side:
                    continue
                fn = getattr(adapter, "produce" if role == "producer" else "consume", None)
                try:
                    if fn is None:
                        raise NotImplementedError
                    probs = (check_produced(root, case, rel, fn(case, rel)) if role == "producer"
                             else check_consumed(root, case, rel, fn))
                except NotImplementedError:
                    counts["not_covered"] += 1
                    print(f"NOT-COVERED {role} {case['id']}")
                    continue
                counts["failed" if probs else "passed"] += 1
                for prob in probs:
                    print(f"FAIL {role} {case['id']} {rel}: {prob}")
    return counts


# ---------------------------------------------------------------- 自测


def run_vectors(path: str) -> list[str]:
    """跑匹配器自测向量;两边的匹配器实现都必须给出与 expect 相同的结论与不匹配路径。"""
    doc = M.load_file(path)
    fails = []
    for vec in doc["vectors"]:
        vid, op = vec["id"], vec["op"]
        if op == "match":
            got = M.match(vec["sample"], vec["actual"], vec.get("mode", "producer"), vec.get("unordered", []),
                          vec.get("optional", []))
            want = sorted(vec.get("mismatch_paths", []))
            if (not got) != vec["expect"] or (not vec["expect"] and got != want):
                fails.append(f"{vid}: 得到 {got},期望 expect={vec['expect']} {want}")
        elif op == "headers":
            got = M.match_headers(vec["sample"], vec["actual"])
            if (not got) != vec["expect"] or (not vec["expect"] and got != sorted(vec.get("mismatch_headers", []))):
                fails.append(f"{vid}: 得到 {got}")
        elif op == "inject":
            got = M.inject_unknown(vec["input"], vec.get("no_inject", []))
            if M.match(vec["output"], got, "producer"):
                fails.append(f"{vid}: 注入结果不符: {M.dumps(got)}")
        elif op == "verdict":
            if M.verdict_ok(vec["case"], vec["variant"], vec["result"]) != vec["expect"]:
                fails.append(f"{vid}: 结论判定不符")
        else:
            fails.append(f"{vid}: 未知 op {op}")
    return fails + _vector_coverage(doc["vectors"])


def _vector_coverage(vectors: list[dict[str, Any]]) -> list[str]:
    """17 §4.4 要求向量覆盖每种占位符(通过与不通过)、多字段、少字段、类型不符、注入与请求严格例外。"""
    seen: set[str] = set()
    for vec in vectors:
        text = M.dumps(vec.get("sample", vec.get("case")))
        for name in ("uuid", "ts", "jwt", "b64url", "kid", "ref", "int", "str", "any"):
            if "{{" + name in text:
                seen.add(f"{name}:{vec.get('expect')}")
        seen.add(f"op:{vec['op']}:{vec.get('expect', True)}")
        if vec["op"] == "match":
            seen.add(f"mode:{vec['mode']}:{vec['expect']}")
            seen.update(f"feature:{k}" for k in ("unordered", "optional") if vec.get(k))
        if vec["op"] == "verdict":
            seen.add("strict:" + str(vec["case"].get("strict_request")) + ":" + vec["variant"])
    need = {f"{n}:{e}" for n in ("uuid", "ts", "jwt", "b64url", "kid", "ref", "int", "str", "any") for e in (True, False)}
    need |= {f"op:{o}:{e}" for o in ("match", "headers", "verdict") for e in (True, False)} | {"op:inject:True"}
    need |= {f"mode:{m}:{e}" for m in ("producer", "consumer") for e in (True, False)}
    need |= {"feature:unordered", "feature:optional", "strict:True:injected", "strict:False:injected"}
    return [f"向量没有覆盖: {k}" for k in sorted(need - seen)]


def _reference_adapter(root: str, side: str, broken: str | None = None) -> Any:
    """自测用的参考适配器:生产方产出实例化后的样例;消费方按用例元数据作答。broken 模拟一种实现缺陷。"""

    class Ref:
        @staticmethod
        def produce(case: dict[str, Any], rel: str) -> dict[str, Any]:
            if case["kind"] == "headers":
                return {"headers": _header_examples(case)}
            body = M.instantiate(sample_of(root, rel), case["values"], salt=case["id"])
            if broken == "extra_key" and isinstance(body, dict):
                body["x_extra"] = 1
            return {"status": case["http_status"], "headers": _header_examples(case), "body": body}

        @staticmethod
        def consume(case: dict[str, Any], rel: str, msg: dict[str, Any]) -> dict[str, Any]:
            body = msg["body"]
            if case["expect_reject"] and broken != "accept_all":
                return {"accepted": False, "code": case["reject_code"], "detail": case["reject_detail"]}
            injected = isinstance(body, dict) and M.INJECT_KEY in body
            if injected and case["strict_request"] and broken not in ("accept_all", "lenient_strict"):
                return {"accepted": False, "code": case["strict_reject_code"]}
            return {"accepted": True}

    return Ref


def _header_examples(case: dict[str, Any]) -> dict[str, str]:
    """参考适配器用的请求头示例值:取 cases.json 里 context.header_examples(lint 保证它们满足各自的正则)。"""
    return dict(case["context"].get("header_examples", {}))


def self_test(root: str) -> int:
    checks: list[tuple[str, str, list[str]]] = []
    checks.append(("17:17-05", "匹配器自测向量", run_vectors(os.path.join(root, "tools", "matcher-vectors.json"))))
    checks.append(("17:G0-20", "样例集结构检查(含无私钥、无签好的令牌、只含样例与工具)", lint(root)))
    checks.append(("17:17-07", "摘要清单与文件一致", manifest_problems(root)))
    checks.append(("17:17-05", "样例实例化后仍匹配自身", _roundtrip(root)))
    checks += _runner_checks(root)
    failed = 0
    for req, name, probs in checks:
        status = "ok  " if not probs else "FAIL"
        print(f"{status} [{req}] {name}")
        for p in probs[:50]:
            print(f"     {p}")
        failed += bool(probs)
    print(f"self-test: {len(checks) - failed} passed, {failed} failed, 0 skipped")
    return 1 if failed else 0


def _roundtrip(root: str) -> list[str]:
    out = []
    for case in load_cases(root)["cases"]:
        if case["kind"] == "headers":
            continue
        for rel in case["files"]:
            doc = M.instantiate(sample_of(root, rel), case["values"], salt=case["id"])
            bad = M.match(sample_of(root, rel), doc, "producer", case["unordered"])
            out += [f"{case['id']} {rel}: {p}" for p in bad]
    return out


def _runner_checks(root: str) -> list[tuple[str, str, list[str]]]:
    """运行器自检:参考适配器全过;三种典型缺陷(生产方多发字段、消费方放过反例、请求严格例外放过未知键)必被抓到。"""
    out = []
    for side in SIDES:
        with _quiet():
            counts = run(root, side, _reference_adapter(root, side), ("producer", "consumer"))
        ok = counts["failed"] == 0 and counts["not_covered"] == 0 and counts["passed"] > 0
        out.append(("17:17-05", f"运行器:{side} 参考实现全过 {counts}", [] if ok else [str(counts)]))
    for broken, roles, req in (("extra_key", ("producer",), "17:17-05"), ("accept_all", ("consumer",), "17:17-05"),
                               ("lenient_strict", ("consumer",), "17:17-05")):
        with _quiet():
            counts = run(root, "zens", _reference_adapter(root, "zens", broken), roles)
        out.append((req, f"运行器:缺陷 {broken} 被抓到 {counts['failed']} 处",
                    [] if counts["failed"] > 0 else ["没有抓到"]))
    return out


class _quiet:
    def __enter__(self) -> None:
        self._old = sys.stdout
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115

    def __exit__(self, *exc: object) -> None:
        sys.stdout.close()
        sys.stdout = self._old


# ---------------------------------------------------------------- 命令行


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="协议样例集:匹配器、运行器与检查")
    ap.add_argument("--self-test", action="store_true", help="匹配器自测向量 + 结构检查 + 摘要清单 + 运行器自检")
    ap.add_argument("--root", default=DEFAULT_ROOT, help="样例集根目录(缺省为本工具所在样例集)")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("lint", help="结构检查")
    mf = sub.add_parser("manifest", help="摘要清单")
    mf.add_argument("--write", action="store_true", help="重写 MANIFEST.sha256(只在本仓库改样例后用)")
    mt = sub.add_parser("match", help="比较一份实际报文与样例")
    mt.add_argument("sample")
    mt.add_argument("actual")
    mt.add_argument("--mode", choices=("producer", "consumer"), default="producer")
    mt.add_argument("--unordered", action="append", default=[])
    mt.add_argument("--optional", action="append", default=[])
    it = sub.add_parser("instantiate", help="打印样例实例化结果")
    it.add_argument("sample")
    rn = sub.add_parser("run", help="以一方身份驱动适配器跑全部用例")
    rn.add_argument("--side", choices=SIDES, required=True)
    rn.add_argument("--adapter", required=True, help="定义 produce(case, file) 与 consume(case, file, msg) 的 .py 文件")
    rn.add_argument("--role", choices=("producer", "consumer", "both"), default="both")
    rn.add_argument("--phase", type=int, default=None)
    args = ap.parse_args(argv)
    root = os.path.abspath(args.root)
    if args.self_test:
        return self_test(root)
    if args.cmd is None:
        ap.print_help()
        return 2
    return _dispatch(args, root)


def _dispatch(args: argparse.Namespace, root: str) -> int:
    if args.cmd == "lint":
        probs = lint(root)
    elif args.cmd == "manifest":
        if args.write:
            with open(os.path.join(root, MANIFEST), "w", encoding="utf-8", newline="\n") as fh:
                fh.write(manifest_text(root))
            print(f"已写 {MANIFEST}")
            return 0
        probs = manifest_problems(root)
    elif args.cmd == "match":
        probs = M.match(M.load_file(args.sample), M.load_file(args.actual), args.mode, args.unordered,
                        args.optional)
    elif args.cmd == "instantiate":
        print(M.dumps(M.instantiate(M.load_file(args.sample))))
        return 0
    else:
        roles = ("producer", "consumer") if args.role == "both" else (args.role,)
        counts = run(root, args.side, load_adapter(args.adapter), roles, args.phase)
        print(f"run {args.side}: {counts['passed']} passed, {counts['failed']} failed, "
              f"{counts['not_covered']} not covered")
        return 0 if counts["failed"] == 0 and counts["not_covered"] == 0 else 1
    for p in probs:
        print(p)
    print(f"{args.cmd}: {len(probs)} problem(s)")
    return 1 if probs else 0


if __name__ == "__main__":
    sys.exit(main())
