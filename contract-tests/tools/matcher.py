"""协议样例匹配器核心(只用 Python 标准库)。

职责:按 README「匹配规则」比较样例与实际报文、为消费方实例化样例、做未知字段注入、判定消费方结论、
比较请求头。上游是 validate.py(运行器与命令行);另一侧的等价实现必须对 matcher-vectors.json 给出
相同结论(含相同的不匹配路径集合),所以这里每条规则都写成可以逐字移植的形式,不依赖 Python 特有的
宽松语义(例如 True == 1、浮点误差、re 的 `$` 可匹配末尾换行)。

数字:读 JSON 时小数一律按 Decimal 读(parse_float=Decimal),整数按 int 读;比较按精确的十进制数值,
布尔永远不等于数字。`{{int}}` 只认不带小数点与指数的整数字面量。
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import re
from decimal import Decimal
from typing import Any, NamedTuple

INJECT_KEY = "x_contract_unknown"
INJECT_VALUE = "unknown"

# 占位符名 → 片段正则(RE2 与 Python 共有子集)。整串占位符另做语义校验(见 _check_whole)。
_FRAGMENTS = {
    "uuid": r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    "ts": r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})",
    "jwt": r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+",
    "kid": r"zk_[0-9]{8}_[0-9a-f]{8}",
    "ref": r"[A-Za-z0-9._:-]{1,128}",
    "int": r"-?(?:0|[1-9][0-9]*)",
    "str": r"(?s:.*)",
}
PLACEHOLDER_RE = re.compile(r"\{\{([a-z0-9]+(?::[0-9]+)?)\}\}")
_B64URL_NAME = re.compile(r"^b64url:([1-9][0-9]{0,4})$")


class SampleError(ValueError):
    """样例本身写错(未知占位符、`{{any}}` 嵌在字符串里等);不是「不匹配」。"""


def loads(text: str) -> Any:
    """按匹配器口径读 JSON:小数为 Decimal;对象里重复的键直接报错(两种实现取值不一致的根源)。"""

    def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise SampleError(f"重复的键 {k!r}")
            out[k] = v
        return out

    return json.loads(text, parse_float=Decimal, object_pairs_hook=_pairs)


def load_file(path: str) -> Any:
    with open(path, encoding="utf-8") as fh:
        return loads(fh.read())


def dumps(value: Any) -> str:
    """输出 JSON(Decimal 转成浮点写出),只用于实例化结果与报告;比较永远走 Decimal。"""
    return json.dumps(to_plain(value), ensure_ascii=False)


def to_plain(value: Any) -> Any:
    """把 Decimal 换成 float,得到标准库 json 能直接写出、各语言都能直接读的值。"""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {k: to_plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [to_plain(v) for v in value]
    return value


# ---------------------------------------------------------------- 占位符


def _fragment(name: str) -> str:
    m = _B64URL_NAME.match(name)
    if m:
        return "[A-Za-z0-9_-]{%d}" % int(m.group(1))
    if name in _FRAGMENTS:
        return _FRAGMENTS[name]
    raise SampleError(f"未知占位符 {{{{{name}}}}}")


def placeholder_names(text: str) -> list[str]:
    return PLACEHOLDER_RE.findall(text)


def whole_placeholder(value: Any) -> str | None:
    """值恰好是一个占位符时返回其名字,否则 None。"""
    if isinstance(value, str):
        m = PLACEHOLDER_RE.fullmatch(value)
        if m:
            _validate_name(m.group(1))
            return m.group(1)
    return None


def _validate_name(name: str) -> None:
    if name == "any":
        return
    _fragment(name)


def template_regex(text: str) -> re.Pattern[str]:
    """把「字面文字 + 占位符」的字符串变成整串匹配的正则;`{{any}}` 不许嵌入。"""
    parts: list[str] = []
    pos = 0
    for m in PLACEHOLDER_RE.finditer(text):
        parts.append(re.escape(text[pos : m.start()]))
        name = m.group(1)
        if name == "any":
            raise SampleError("{{any}} 只能作为整个值,不能嵌在字符串里")
        parts.append("(?:" + _fragment(name) + ")")
        pos = m.end()
    parts.append(re.escape(text[pos:]))
    return re.compile("".join(parts))


def is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_number(value: Any) -> bool:
    return (isinstance(value, int) and not isinstance(value, bool)) or isinstance(value, (Decimal, float))


def _valid_date(y: int, mo: int, d: int) -> bool:
    try:
        _dt.date(y, mo, d)
    except ValueError:
        return False
    return True


def _check_ts(s: str) -> bool:
    if not re.fullmatch(_FRAGMENTS["ts"], s):
        return False
    date, _, rest = s.partition("T")
    y, mo, d = (int(x) for x in date.split("-"))
    hh, mm, ss = int(rest[0:2]), int(rest[3:5]), int(rest[6:8])
    if not _valid_date(y, mo, d) or hh > 23 or mm > 59 or ss > 59:
        return False
    if rest.endswith("Z"):
        return True
    off = rest[-6:]
    return int(off[1:3]) <= 23 and int(off[4:6]) <= 59


def _check_whole(name: str, value: Any) -> bool:
    """整串占位符的类型匹配(含语义校验:时间合法、kid 的日期合法)。"""
    if name == "any":
        return True
    if name == "int":
        return is_int(value)
    if not isinstance(value, str):
        return False
    if name == "str":
        return True
    if name == "ts":
        return _check_ts(value)
    if not re.fullmatch(_fragment(name), value):
        return False
    if name == "kid":
        ymd = value[3:11]
        return _valid_date(int(ymd[0:4]), int(ymd[4:6]), int(ymd[6:8]))
    return True


# ---------------------------------------------------------------- 路径


def ptr_escape(seg: str) -> str:
    return seg.replace("~", "~0").replace("/", "~1")


def ptr_split(pointer: str) -> list[str]:
    if pointer == "":
        return []
    if not pointer.startswith("/"):
        raise SampleError(f"路径须以 / 开头: {pointer!r}")
    return [s.replace("~1", "/").replace("~0", "~") for s in pointer[1:].split("/")]


def ptr_join(base: str, seg: str | int) -> str:
    return base + "/" + ptr_escape(str(seg))


def pattern_matches(pattern: str, pointer: str) -> bool:
    """路径模式:JSON Pointer,`*` 段匹配任意一个键或下标。"""
    ps, qs = ptr_split(pattern), ptr_split(pointer)
    return len(ps) == len(qs) and all(p == "*" or p == q for p, q in zip(ps, qs, strict=True))


def _any_pattern(patterns: list[str], pointer: str) -> bool:
    return any(pattern_matches(p, pointer) for p in patterns)


def resolve(doc: Any, pattern: str) -> list[tuple[str, Any]]:
    """取出模式命中的全部 (路径, 值);用于检查 cases.json 里写的路径确实存在。"""
    found: list[tuple[str, Any]] = [("", doc)]
    for seg in ptr_split(pattern):
        nxt: list[tuple[str, Any]] = []
        for path, val in found:
            if isinstance(val, dict):
                keys = list(val) if seg == "*" else ([seg] if seg in val else [])
                nxt.extend((ptr_join(path, k), val[k]) for k in keys)
            elif isinstance(val, list):
                idx = range(len(val)) if seg == "*" else ([int(seg)] if seg.isdigit() and int(seg) < len(val) else [])
                nxt.extend((ptr_join(path, i), val[i]) for i in idx)
        found = nxt
    return found


# ---------------------------------------------------------------- 匹配


class _Rules(NamedTuple):
    unordered: list[str]
    optional: list[str]


def match(sample: Any, actual: Any, mode: str = "producer", unordered: list[str] | None = None,
          optional: list[str] | None = None) -> list[str]:
    """返回不匹配路径的排序列表;空列表即匹配。

    mode = producer:对象键集合必须完全相同(多一个、少一个都算);consumer:实际多出的键忽略。
    unordered:命中的数组按多重集合比较;命中的字符串按空格切分后按多重集合比较。
    optional:命中的键可以缺席(在场时照常比较);同一 MAJOR 内新增的可选字段靠它让旧实现继续通过。
    """
    if mode not in ("producer", "consumer"):
        raise ValueError(mode)
    out: set[str] = set()
    _match(sample, actual, "", mode, _Rules(unordered or [], optional or []), out)
    return sorted(out)


def _match(exp: Any, act: Any, path: str, mode: str, rules: _Rules, out: set[str]) -> None:
    name = whole_placeholder(exp)
    if name is not None:
        if not _check_whole(name, act):
            out.add(path)
        return
    if isinstance(exp, str) and placeholder_names(exp):
        if not isinstance(act, str) or not template_regex(exp).fullmatch(act):
            out.add(path)
        return
    if isinstance(exp, dict):
        _match_object(exp, act, path, mode, rules, out)
    elif isinstance(exp, list):
        _match_array(exp, act, path, mode, rules, out)
    elif isinstance(exp, str) and _any_pattern(rules.unordered, path):
        if not isinstance(act, str) or sorted(exp.split()) != sorted(act.split()):
            out.add(path)
    elif not scalar_equal(exp, act):
        out.add(path)


def scalar_equal(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if a is None or b is None:
        return a is None and b is None
    if is_number(a) or is_number(b):
        return is_number(a) and is_number(b) and Decimal(str(a)) == Decimal(str(b))
    if isinstance(a, str) or isinstance(b, str):
        return isinstance(a, str) and isinstance(b, str) and a == b
    raise TypeError(f"不是 JSON 标量: {type(a).__name__}")


def _match_object(exp: dict[str, Any], act: Any, path: str, mode: str, rules: _Rules, out: set[str]) -> None:
    if not isinstance(act, dict):
        out.add(path)
        return
    for key, sub in exp.items():
        child = ptr_join(path, key)
        if key not in act:
            if not _any_pattern(rules.optional, child):
                out.add(child)
        else:
            _match(sub, act[key], child, mode, rules, out)
    if mode == "producer":
        for key in act:
            if key not in exp:
                out.add(ptr_join(path, key))


def _match_array(exp: list[Any], act: Any, path: str, mode: str, rules: _Rules, out: set[str]) -> None:
    if not isinstance(act, list) or len(act) != len(exp):
        out.add(path)
        return
    if _any_pattern(rules.unordered, path):
        if not _perfect_matching(exp, act, path, mode, rules):
            out.add(path)
        return
    for i, (e, a) in enumerate(zip(exp, act, strict=True)):
        _match(e, a, ptr_join(path, i), mode, rules, out)


def _perfect_matching(exp: list[Any], act: list[Any], path: str, mode: str, rules: _Rules) -> bool:
    """多重集合比较:能否把每个样例元素配给一个不同的实际元素且逐个匹配(回溯,规模很小)。"""
    ok = [[not _sub_mismatch(e, a, ptr_join(path, j), mode, rules) for j, a in enumerate(act)] for e in exp]
    used = [False] * len(act)

    def assign(i: int) -> bool:
        if i == len(exp):
            return True
        for j in range(len(act)):
            if ok[i][j] and not used[j]:
                used[j] = True
                if assign(i + 1):
                    return True
                used[j] = False
        return False

    return assign(0)


def _sub_mismatch(exp: Any, act: Any, path: str, mode: str, rules: _Rules) -> bool:
    sub: set[str] = set()
    _match(exp, act, path, mode, rules, sub)
    return bool(sub)


# ---------------------------------------------------------------- 请求头


def match_headers(expected: dict[str, str], actual: dict[str, str]) -> list[str]:
    """请求头:名字不区分大小写、必须出现,值按给出的正则整串匹配;实际多出的头不管。返回缺失或不符的头名(小写,排序)。"""
    low = {k.lower(): v for k, v in actual.items()}
    bad = []
    for name, pattern in expected.items():
        val = low.get(name.lower())
        if not isinstance(val, str) or not re.fullmatch(pattern, val):
            bad.append(name.lower())
    return sorted(bad)


_RE2_FORBIDDEN = re.compile(r"\(\?[=!<]|\\[1-9]|\(\?P=|\\Z|\\A")


def check_regex(pattern: str) -> str | None:
    """请求头正则只许用 RE2 与 Python 共有的写法;返回问题描述或 None。"""
    if _RE2_FORBIDDEN.search(pattern):
        return "用了 RE2 不支持的写法(前后瞻、反向引用、\\A、\\Z)"
    try:
        re.compile(pattern)
    except re.error as exc:
        return f"正则写错: {exc}"
    return None


# ---------------------------------------------------------------- 注入与结论


def drop_paths(value: Any, patterns: list[str], path: str = "") -> Any:
    """返回去掉命中 patterns 的对象键后的副本;用来验证消费方在可选键缺席时也照常接受。"""
    if isinstance(value, dict):
        return {k: drop_paths(v, patterns, ptr_join(path, k)) for k, v in value.items()
                if not _any_pattern(patterns, ptr_join(path, k))}
    if isinstance(value, list):
        return [drop_paths(v, patterns, ptr_join(path, i)) for i, v in enumerate(value)]
    return value


def inject_unknown(value: Any, skip: list[str] | None = None, path: str = "") -> Any:
    """在每一层对象里加入未知键 x_contract_unknown(值为 "unknown");skip 命中的子树原样保留。

    skip 用于「键本身是数据」的开放映射(工具参数、JSON Schema、记录 data),那里加键改变的是数据而不是协议。
    """
    skip = skip or []
    if _any_pattern(skip, path):
        return value
    if isinstance(value, dict):
        out = {k: inject_unknown(v, skip, ptr_join(path, k)) for k, v in value.items()}
        out[INJECT_KEY] = INJECT_VALUE
        return out
    if isinstance(value, list):
        return [inject_unknown(v, skip, ptr_join(path, i)) for i, v in enumerate(value)]
    return value


def verdict_ok(case: dict[str, Any], variant: str, result: dict[str, Any]) -> bool:
    """消费方结论是否符合用例。variant = plain(原样)或 injected(注入未知键后)。

    result = {"accepted": bool, "code": str|None, "detail": {...}?}。
    """
    accepted = bool(result.get("accepted"))
    code = result.get("code")
    if case.get("expect_reject"):
        return not accepted and code == case.get("reject_code") and _detail_ok(case.get("reject_detail"), result.get("detail"))
    if variant == "injected" and case.get("strict_request"):
        return not accepted and code == case.get("strict_reject_code")
    return accepted


def _detail_ok(expected: dict[str, Any] | None, got: Any) -> bool:
    """reject_detail 的每个键:实际值是数组时期望值须在其中,否则须相等。"""
    if not expected:
        return True
    if not isinstance(got, dict):
        return False
    for key, want in expected.items():
        have = got.get(key)
        if isinstance(have, list):
            if not any(scalar_equal(want, h) for h in have if not isinstance(h, (dict, list))):
                return False
        elif isinstance(have, (dict, list)) or not scalar_equal(want, have):
            return False
    return True


# ---------------------------------------------------------------- 实例化


_TS_DEFAULT = "2027-01-05T10:00:00+08:00"


def _seed(path: str, salt: str) -> str:
    return hashlib.sha256((salt + "|" + path).encode("utf-8")).hexdigest()


def _example(name: str, path: str, salt: str) -> Any:
    h = _seed(path, salt)
    if name == "uuid":
        return f"{h[0:8]}-{h[8:12]}-4{h[13:16]}-a{h[17:20]}-{h[20:32]}"
    if name == "ts":
        return _TS_DEFAULT
    if name == "jwt":
        # 形似令牌的占位串:三段分别是 header、payload、signature 的 base64url 字样,不是任何人签的令牌。
        return "aGVhZGVy.cGF5bG9hZA.c2lnbmF0dXJl"
    if name == "kid":
        return "zk_20270105_" + h[0:8]
    if name == "ref":
        return "ref_" + h[0:12]
    if name == "int":
        return 1
    if name == "str":
        return "sample-" + h[0:6]
    if name == "any":
        return None
    m = _B64URL_NAME.match(name)
    if m:
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        n = int(m.group(1))
        digest = hashlib.sha256((h * (n // 64 + 1)).encode()).hexdigest() * (n // 64 + 1)
        return "".join(alphabet[int(digest[i % len(digest)], 16) * 4 % 64] for i in range(n))
    raise SampleError(name)


def instantiate(sample: Any, values: dict[str, Any] | None = None, salt: str = "", path: str = "") -> Any:
    """把样例里的占位符换成确定的示例值,给消费方解析用。values 按精确路径覆盖(cases.json 的 values)。"""
    values = values or {}
    if path in values:
        return values[path]
    name = whole_placeholder(sample)
    if name is not None:
        return _example(name, path, salt)
    if isinstance(sample, str) and placeholder_names(sample):
        def _sub(m: re.Match[str]) -> str:
            return str(_example(m.group(1), path + "#" + str(m.start()), salt))

        return PLACEHOLDER_RE.sub(_sub, sample)
    if isinstance(sample, dict):
        return {k: instantiate(v, values, salt, ptr_join(path, k)) for k, v in sample.items()}
    if isinstance(sample, list):
        return [instantiate(v, values, salt, ptr_join(path, i)) for i, v in enumerate(sample)]
    return sample
