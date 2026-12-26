"""部署配置与启动校验(14 §3.2、§3.6)。

范围:14 §3.2 总表里进 df-server、df-worker、df-tools(容器列含 S/W/T)的 `DF_*` 变量。

这是读取这些环境变量的**唯一**位置(00 §5.1 单一位置清单;`scripts/check_env.py` 检查 5 用语法树核对
本文件的变量名集合 = 总表 S/W/T 集合,所以每个变量名都以完整字面量出现在 `_SPECS` 里)。

口径(14 §3.1、§3.6):
- 空串等同未设;布尔只认小写 `true` / `false`;内存写 `MiB` / `GiB`。
- 校验一次列出全部问题,每条只含「变量名 + 原因码」,**从不含变量值**(14-08、15:D-02)。
- 只对本角色容器列里有的变量做必填与格式校验(例如 `DF_BACKUP_KEY` 只进 T)。
- 分离自检(16 §4.3)的第 1、4 条在这里做:第 4 条要同时读主程序地址与元数据库地址,而主程序地址
  按架构守卫 `zens-client` 只能在 bridge 与本文件里读(16:SEP-1.7),所以比较放在本文件。
  第 2、3 条要连库,在 `store.selfcheck`。
"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

# 本版本所属的施工分期(18)。档 3 在期四提供(14 §3.6 第 3 条)。
CURRENT_PHASE = 1
DATA_DIR = "/data"  # 14 §2.2:容器内挂载点固定,部署后不得更改(08 §4.3、HC-36)


class Role(StrEnum):
    SERVER = "S"
    WORKER = "W"
    TOOLS = "T"


class Secret:
    """密钥类取值的包装:repr/str 不暴露值,只有 `reveal()` 拿得到(14 §3.6、15 §6.1)。"""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(***)"

    __str__ = __repr__

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Secret) and other._value == self._value

    def __hash__(self) -> int:
        return hash(self._value)


@dataclass(frozen=True)
class Problem:
    """一条校验失败:变量名 + 原因码(14 §3.6 失败标识)。不带值。"""

    var: str
    code: str

    def __str__(self) -> str:
        return f"{self.var}: {self.code}"


class ConfigError(Exception):
    def __init__(self, problems: list[Problem]) -> None:
        self.problems = tuple(problems)
        super().__init__("; ".join(str(p) for p in self.problems))


# ---------------------------------------------------------------- 取值解析


class _Invalid(Exception):
    pass


_URL_ORIGIN = re.compile(r"^https?://[^/?#@]+$")  # 14 §3.2:只协议、主机、端口
_HTTPS_ORIGIN = re.compile(r"^https://[^/?#@]+$")
_PAIRING = re.compile(r"^zp1_[a-z2-7]{32}$")  # 03 §1.2
_MEMORY = re.compile(r"^([1-9][0-9]*)(MiB|GiB)$")
_BUCKET = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_BIGENGINE_QUERY = re.compile(r"^mysql://[^/?#@]+(\?ssl=required)?$")


def _text(raw: str) -> str:
    return raw


def _bool(raw: str) -> bool:
    if raw not in ("true", "false"):
        raise _Invalid
    return raw == "true"


def _int(low: int, high: int) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        if not re.fullmatch(r"-?[0-9]+", raw):
            raise _Invalid
        value = int(raw)
        if not low <= value <= high:
            raise _Invalid
        return value

    return parse


def _choice(*options: str) -> Callable[[str], str]:
    def parse(raw: str) -> str:
        if raw not in options:
            raise _Invalid
        return raw

    return parse


def _pattern(regex: re.Pattern[str]) -> Callable[[str], str]:
    def parse(raw: str) -> str:
        if not regex.match(raw):
            raise _Invalid
        return raw

    return parse


def _key32(raw: str) -> Secret:
    """标准 Base64,解码后恰 32 字节(15 §4.2)。"""
    try:
        decoded = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise _Invalid from exc
    if len(decoded) != 32:
        raise _Invalid
    return Secret(raw)


def _secret(raw: str) -> Secret:
    return Secret(raw)


def _pg_url(raw: str) -> Secret:
    parts = urlsplit(raw)
    if parts.scheme not in ("postgresql", "postgres") or not parts.hostname:
        raise _Invalid
    return Secret(raw)


def _http_url(raw: str) -> str:
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.hostname or len(raw) > 500:
        raise _Invalid
    return raw


def _memory_mib(low: int | None = None, high: int | None = None) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        match = _MEMORY.match(raw)
        if not match:
            raise _Invalid
        mib = int(match.group(1)) * (1024 if match.group(2) == "GiB" else 1)
        if (low is not None and mib < low) or (high is not None and mib > high):
            raise _Invalid
        return mib

    return parse


def _egress_items(raw: str) -> tuple[str, ...]:
    items = tuple(i.strip().lower() for i in raw.split(",") if i.strip())
    for item in items:
        if "/" in item:
            try:
                ipaddress.ip_network(item, strict=False)
            except ValueError as exc:
                raise _Invalid from exc
        elif not re.fullmatch(r"[a-z0-9]([a-z0-9.:-]{0,251}[a-z0-9])?", item):
            raise _Invalid
    return items


def _s3_prefix(raw: str) -> str:
    if raw.startswith("/") or raw.endswith("/"):
        raise _Invalid
    return raw


def _data_dir(raw: str) -> str:
    if raw != DATA_DIR:
        raise _Invalid
    return raw


# ------------------------------------------------ 变量表(14 §3.2,容器列含 S/W/T 的 65 个)

S, W, T = Role.SERVER, Role.WORKER, Role.TOOLS
SW = frozenset({S, W})
SWT = frozenset({S, W, T})


@dataclass(frozen=True)
class _Spec:
    name: str
    roles: frozenset[Role]
    parse: Callable[[str], Any]
    default: Any = None
    required: bool = False  # 无条件必填;条件必填在 _cross_checks 里判


def _spec(
    name: str,
    roles: frozenset[Role] | Role,
    parse: Callable[[str], Any],
    default: Any = None,
    *,
    required: bool = False,
) -> _Spec:
    role_set = roles if isinstance(roles, frozenset) else frozenset({roles})
    return _Spec(name, role_set, parse, default, required)


_SPECS: tuple[_Spec, ...] = (
    _spec("DF_DEPLOY_MODE", SWT, _choice("single", "saas"), required=True),
    _spec("DF_TIER", SWT, _choice("1", "2", "3"), required=True),
    _spec("DF_PUBLIC_URL", SW, _pattern(_URL_ORIGIN), required=True),
    _spec("DF_CALLBACK_URL", SW, _pattern(_URL_ORIGIN)),
    _spec("DF_JOBS_EMBEDDED", S, _bool, False),
    _spec("DF_DATA_DIR", SWT, _data_dir, DATA_DIR),
    _spec("DF_TRUST_PROXY", S, _bool, False),
    _spec("DF_LOG_LEVEL", SWT, _choice("DEBUG", "INFO", "WARNING", "ERROR"), "INFO"),
    _spec("DF_ZENS_URL", SW, _pattern(_URL_ORIGIN), required=True),
    _spec("DF_ZENS_WEB_URL", S, _pattern(_URL_ORIGIN)),
    _spec("DF_ZENS_CA_FILE", SW, _text),
    _spec("DF_PAIRING_CODE", S, lambda raw: Secret(_pattern(_PAIRING)(raw))),
    _spec("DF_DB_URL", SWT, _pg_url, required=True),
    _spec("DF_DB_ADMIN_URL", SWT, _pg_url, required=True),
    _spec("DF_DB_POOL_SIZE", SW, _int(2, 50)),
    _spec("DF_MASTER_KEY", SWT, _key32, required=True),
    _spec("DF_MASTER_KEY_PREVIOUS", SWT, _key32),
    _spec("DF_BACKUP_KEY", T, _key32),
    _spec("DF_EGRESS_ALLOW", SW, _egress_items, ()),
    _spec("DF_LAKE_STORAGE", SWT, _choice("local", "s3"), "local"),
    _spec("DF_LAKE_S3_ENDPOINT", SWT, _http_url),
    _spec("DF_LAKE_S3_REGION", SWT, _text),
    _spec("DF_LAKE_S3_URL_STYLE", SWT, _choice("vhost", "path"), "vhost"),
    _spec("DF_LAKE_S3_BUCKET", SWT, _pattern(_BUCKET)),
    _spec("DF_LAKE_S3_PREFIX", SWT, _s3_prefix, ""),
    _spec("DF_LAKE_S3_ACCESS_KEY_ID", SWT, _text),
    _spec("DF_LAKE_S3_SECRET_ACCESS_KEY", SWT, _secret),
    _spec("DF_ENGINE_MAX_INSTANCES", S, _int(1, 200), 20),
    _spec("DF_ENGINE_MEMORY_BUDGET", SW, _memory_mib()),
    _spec("DF_ENGINE_TENANT_CONCURRENCY", S, _int(1, 16), 4),
    _spec("DF_ENGINE_HOSTS", S, _int(1, 8), 2),
    _spec("DF_WORKER_CONCURRENCY", W, _int(1, 16), 2),
    _spec("DF_WORKER_THREADS", W, _int(1, 16), 2),
    _spec("DF_WORKER_TASK_MEMORY", W, _memory_mib(256, 8192), 512),
    _spec("DF_TENANT_MAX_RUNNING_JOBS", SW, _int(1, 16), 2),
    _spec("DF_SCHEDULE_MIN_INTERVAL_SECONDS", SW, _int(60, 86400)),
    _spec("DF_ORG_POLL_SECONDS", S, _int(10, 300), 30),
    _spec("DF_ORG_MAX_STALE_SECONDS", S, _int(60, 3600), 600),
    _spec("DF_INHERIT_TTL_SECONDS", S, _int(10, 600), 60),
    _spec("DF_INHERIT_MAX_KEYS", S, _int(1000, 200000), 20000),
    _spec("DF_ACCESS_LOG_RETENTION_DAYS", SW, _int(30, 1095), 180),
    _spec("DF_AI_ENABLED", SW, _bool, True),
    _spec("DF_AI_DEBUG_LOG", SW, _bool, False),
    _spec("DF_LLM_PROVIDER", SW, _choice("fake", "openai_compatible", "anthropic"), "fake"),
    _spec("DF_LLM_BASE_URL", SW, _http_url),
    _spec("DF_LLM_API_KEY", SW, _secret),
    _spec("DF_LLM_MODEL", SW, _text),
    _spec("DF_LLM_TIMEOUT_SECONDS", SW, _int(5, 300), 60),
    _spec("DF_LLM_MAX_RETRIES", SW, _int(0, 5), 2),
    _spec("DF_LLM_MAX_OUTPUT_TOKENS", SW, _int(256, 64000), 8000),
    _spec("DF_LLM_CONCURRENCY", SW, _int(1, 32), 4),
    _spec("DF_EMBEDDING_PROVIDER", SW, _choice("none", "fake", "openai_compatible"), "none"),
    _spec("DF_EMBEDDING_BASE_URL", SW, _http_url),
    _spec("DF_EMBEDDING_API_KEY", SW, _secret),
    _spec("DF_EMBEDDING_MODEL", SW, _text),
    _spec("DF_EMBEDDING_DIM", SW, _int(1, 16000)),
    _spec("DF_RELAY_PUBLIC_URL", S, _pattern(_HTTPS_ORIGIN)),
    _spec("DF_RELAY_INTERNAL_KEY", SW, _key32),
    _spec("DF_RELAY_DIAL_ADDR", SW, _pattern(re.compile(r"^[a-z0-9.-]+:[0-9]{1,5}$"))),
    _spec("DF_BIGENGINE_KIND", SW, _choice("none", "doris", "starrocks"), "none"),
    _spec("DF_BIGENGINE_QUERY_URL", SW, _pattern(_BIGENGINE_QUERY)),
    _spec("DF_BIGENGINE_LOAD_URL", W, _pattern(_URL_ORIGIN)),
    _spec("DF_BIGENGINE_ADMIN_USER", W, _pattern(re.compile(r"^.{1,64}$"))),
    _spec("DF_BIGENGINE_ADMIN_PASSWORD", W, _secret),
    _spec("DF_BIGENGINE_CA_FILE", SW, _text),
)
SPEC_NAMES = tuple(s.name for s in _SPECS)
_POOL_DEFAULT = {S: 10, W: 5, T: 3}


@dataclass(frozen=True)
class Settings:
    """校验通过的配置。属性名 = 变量名去掉 `DF_` 后小写;不属于本角色的变量取缺省值。"""

    role: Role
    values: Mapping[str, Any]
    warnings: tuple[str, ...] = field(default=())

    def __getattr__(self, attr: str) -> Any:
        try:
            return self.values["DF_" + attr.upper()]
        except KeyError:
            raise AttributeError(attr) from None

    # 常用项给出显式类型,调用方不用到处 cast。
    @property
    def deploy_mode(self) -> str:
        return str(self.values["DF_DEPLOY_MODE"])

    @property
    def tier(self) -> int:
        return int(self.values["DF_TIER"])

    @property
    def db_url(self) -> Secret:
        return _required_secret(self.values, "DF_DB_URL")

    @property
    def db_admin_url(self) -> Secret:
        return _required_secret(self.values, "DF_DB_ADMIN_URL")

    @property
    def db_pool_size(self) -> int:
        return int(self.values["DF_DB_POOL_SIZE"])

    @property
    def master_key(self) -> Secret:
        return _required_secret(self.values, "DF_MASTER_KEY")

    @property
    def master_key_previous(self) -> Secret | None:
        value = self.values["DF_MASTER_KEY_PREVIOUS"]
        return value if isinstance(value, Secret) else None

    @property
    def log_level(self) -> str:
        return str(self.values["DF_LOG_LEVEL"])

    @property
    def data_dir(self) -> str:
        return str(self.values["DF_DATA_DIR"])

    @property
    def tenant_max_running_jobs(self) -> int:
        return int(self.values["DF_TENANT_MAX_RUNNING_JOBS"])

    @property
    def zens_url(self) -> str:  # 只给 bridge 用(架构守卫 zens-client)
        return str(self.values["DF_ZENS_URL"])

    def service_egress_denials(self) -> tuple[tuple[str, int], ...]:
        """Own service host/port deny entries for unrelated outbound providers.

        Interpret protected addresses only here. Callers get defensive deny
        entries, never main-program client configuration or credentials.
        """
        endpoints: list[tuple[str, int]] = []
        for name in ("DF_ZENS_URL", "DF_ZENS_WEB_URL", "DF_PUBLIC_URL", "DF_CALLBACK_URL"):
            value = self.values.get(name)
            if value is None:
                continue
            parts = urlsplit(str(value))
            if not parts.hostname or parts.scheme not in ("http", "https"):
                raise ValueError("invalid protected service")
            endpoints.append(
                (parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
            )
        return tuple(dict.fromkeys(endpoints))


def _required_secret(values: Mapping[str, Any], name: str) -> Secret:
    value = values[name]
    if not isinstance(value, Secret):
        raise AttributeError(name)
    return value


def load_settings(env: Mapping[str, str], role: Role, *, phase: int = CURRENT_PHASE) -> Settings:
    """读取并校验(14 §3.6 第 1–6、12、13 条);有问题抛 ConfigError,一次列全。

    第 7–11 条要连库或看磁盘,在 `datafoundation.startup` 里做。
    """
    problems: list[Problem] = []
    values: dict[str, Any] = {}
    for spec in _SPECS:
        raw = env.get(spec.name, "")
        applies = role in spec.roles
        if raw == "" or not applies:
            if applies and spec.required:
                problems.append(Problem(spec.name, "missing"))
            values[spec.name] = spec.default
            continue
        try:
            values[spec.name] = spec.parse(raw)
        except _Invalid:
            problems.append(Problem(spec.name, "invalid"))
            values[spec.name] = spec.default
    if values["DF_DB_POOL_SIZE"] is None:
        values["DF_DB_POOL_SIZE"] = _POOL_DEFAULT[role]
    if values["DF_SCHEDULE_MIN_INTERVAL_SECONDS"] is None and values["DF_DEPLOY_MODE"]:
        values["DF_SCHEDULE_MIN_INTERVAL_SECONDS"] = (
            300 if values["DF_DEPLOY_MODE"] == "saas" else 60
        )
    if role in (S, W):
        values["DF_CALLBACK_URL"] = values["DF_CALLBACK_URL"] or values["DF_PUBLIC_URL"]
        values["DF_ZENS_WEB_URL"] = values["DF_ZENS_WEB_URL"] or values["DF_ZENS_URL"]
    if values["DF_EMBEDDING_DIM"] is None and values["DF_EMBEDDING_PROVIDER"] == "fake":
        values["DF_EMBEDDING_DIM"] = 256
    present = {p.var for p in problems}
    problems.extend(_cross_checks(values, role, phase, present))
    if problems:
        raise ConfigError(_dedupe(problems))
    return Settings(role=role, values=values, warnings=tuple(_warnings(values, role)))


def _dedupe(problems: list[Problem]) -> list[Problem]:
    return list(dict.fromkeys(problems))


def _cross_checks(v: Mapping[str, Any], role: Role, phase: int, present: set[str]) -> list[Problem]:
    out: list[Problem] = []

    def add(var: str, code: str) -> None:
        out.append(Problem(var, code))

    def is_set(name: str) -> bool:
        return v[name] not in (None, "", ())

    tier = v["DF_TIER"]
    saas = v["DF_DEPLOY_MODE"] == "saas"
    # 3 期四之前档 3 不可用
    if tier == "3" and phase < 4:
        add("DF_TIER", "tier_not_available")
    # 4 档位冲突
    if tier in ("2", "3") and v["DF_JOBS_EMBEDDED"]:
        add("DF_JOBS_EMBEDDED", "tier_conflict")
    if v["DF_LAKE_STORAGE"] == "s3" and tier == "1":
        add("DF_LAKE_STORAGE", "tier_conflict")
    if v["DF_BIGENGINE_KIND"] != "none" and tier != "3":
        add("DF_BIGENGINE_KIND", "tier_conflict")
    overlay = is_set("DF_RELAY_DIAL_ADDR")
    if overlay and tier != "3":
        add("DF_RELAY_DIAL_ADDR", "tier_conflict")
    # 4a 档 3 覆盖文件与大引擎的配套变量(《22》§10)
    if overlay:
        for name in ("DF_RELAY_PUBLIC_URL", "DF_RELAY_INTERNAL_KEY"):
            if role in _roles(name) and not is_set(name) and name not in present:
                add(name, "missing")
    if is_set("DF_RELAY_INTERNAL_KEY") and v["DF_RELAY_INTERNAL_KEY"] == v["DF_MASTER_KEY"]:
        add("DF_RELAY_INTERNAL_KEY", "invalid")
    if v["DF_BIGENGINE_KIND"] != "none":
        for name in ("DF_BIGENGINE_QUERY_URL", "DF_BIGENGINE_LOAD_URL"):
            if role in _roles(name) and not is_set(name) and name not in present:
                add(name, "missing")
    # 同一密钥不能复用(15 §4.2、§4.8)
    if is_set("DF_MASTER_KEY_PREVIOUS") and v["DF_MASTER_KEY_PREVIOUS"] == v["DF_MASTER_KEY"]:
        add("DF_MASTER_KEY_PREVIOUS", "invalid")
    if is_set("DF_BACKUP_KEY") and v["DF_BACKUP_KEY"] == v["DF_MASTER_KEY"]:
        add("DF_BACKUP_KEY", "invalid")
    # 对象存储的必填项
    if v["DF_LAKE_STORAGE"] == "s3":
        for name in (
            "DF_LAKE_S3_ENDPOINT",
            "DF_LAKE_S3_REGION",
            "DF_LAKE_S3_BUCKET",
            "DF_LAKE_S3_ACCESS_KEY_ID",
            "DF_LAKE_S3_SECRET_ACCESS_KEY",
        ):
            if not is_set(name) and name not in present:
                add(name, "missing")
    # 5 SaaS 禁止项
    if saas:
        if is_set("DF_PUBLIC_URL") and not str(v["DF_PUBLIC_URL"]).startswith("https://"):
            add("DF_PUBLIC_URL", "saas_forbidden")
        endpoint = v["DF_LAKE_S3_ENDPOINT"]
        if endpoint and not str(endpoint).startswith("https://"):
            add("DF_LAKE_S3_ENDPOINT", "saas_forbidden")
        if v["DF_EGRESS_ALLOW"]:
            add("DF_EGRESS_ALLOW", "saas_forbidden")
        if v["DF_AI_DEBUG_LOG"]:
            add("DF_AI_DEBUG_LOG", "saas_forbidden")
        if v["DF_LOG_LEVEL"] == "DEBUG":
            add("DF_LOG_LEVEL", "saas_forbidden")
        query = v["DF_BIGENGINE_QUERY_URL"]
        if query and not str(query).endswith("?ssl=required"):
            add("DF_BIGENGINE_QUERY_URL", "saas_forbidden")
    # 6 外呼放行不得覆盖永不放行的地址(06 §10.2 第 6 条)
    if v["DF_EGRESS_ALLOW"] and _egress_hits_forbidden(v["DF_EGRESS_ALLOW"], v["DF_DB_URL"]):
        add("DF_EGRESS_ALLOW", "egress_allow_forbidden")
    # 12 模型配置(10 §2.1)
    if role in (S, W):
        out.extend(_ai_checks(v, present))
    # 13 主程序地址必须 https,本机联调地址除外(15 DV-26)
    zens = v["DF_ZENS_URL"]
    if role in (S, W) and zens and zens.startswith("http://") and not _is_loopback_url(zens):
        add("DF_ZENS_URL", "zens_url_not_https")
    return out


def _roles(name: str) -> frozenset[Role]:
    return next(s.roles for s in _SPECS if s.name == name)


def _ai_checks(v: Mapping[str, Any], present: set[str]) -> list[Problem]:
    out: list[Problem] = []
    provider = v["DF_LLM_PROVIDER"]
    if provider != "fake":
        needed = ["DF_LLM_API_KEY", "DF_LLM_MODEL"]
        if provider == "openai_compatible":
            needed.append("DF_LLM_BASE_URL")
        out += [Problem(n, "ai_config_missing") for n in needed if not v[n] and n not in present]
    if v["DF_EMBEDDING_PROVIDER"] == "openai_compatible":
        # 可沿用 LLM 的地址与密钥(14 §3.2)
        if not (v["DF_EMBEDDING_BASE_URL"] or v["DF_LLM_BASE_URL"]):
            out.append(Problem("DF_EMBEDDING_BASE_URL", "ai_config_missing"))
        if not (v["DF_EMBEDDING_API_KEY"] or v["DF_LLM_API_KEY"]):
            out.append(Problem("DF_EMBEDDING_API_KEY", "ai_config_missing"))
        if not v["DF_EMBEDDING_MODEL"]:
            out.append(Problem("DF_EMBEDDING_MODEL", "ai_config_missing"))
    return out


# 06 §10.2 第 6 条「永远禁止」+ 本机与链路本地(本机、元数据地址不能被白名单放开)。
_NEVER_ALLOW = tuple(
    ipaddress.ip_network(n)
    for n in (
        "127.0.0.0/8",
        "::1/128",
        "0.0.0.0/8",
        "::/128",
        "169.254.0.0/16",
        "fe80::/10",
        "100.100.100.200/32",
        "fd00:ec2::254/128",
    )
)


def _egress_hits_forbidden(items: tuple[str, ...], db_url: Secret | None) -> bool:
    db_host = (urlsplit(db_url.reveal()).hostname or "").lower() if db_url else ""
    for item in items:
        if "/" in item:
            net = ipaddress.ip_network(item, strict=False)
            if any(net.version == bad.version and net.overlaps(bad) for bad in _NEVER_ALLOW):
                return True
            if db_host and _ip_in(db_host, net):
                return True
            continue
        if item in ("localhost", "localhost.localdomain") or (db_host and item == db_host):
            return True
        try:
            addr = ipaddress.ip_address(item)
        except ValueError:
            continue
        if any(addr.version == bad.version and addr in bad for bad in _NEVER_ALLOW):
            return True
    return False


def _ip_in(host: str, net: ipaddress.IPv4Network | ipaddress.IPv6Network) -> bool:
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr.version == net.version and addr in net


def _is_loopback_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _warnings(v: Mapping[str, Any], role: Role) -> list[str]:
    """不算失败、但每次启动记一条警告并在 /readyz 附上的情形(14 §3.6 末段、15 DV-27)。"""
    out: list[str] = []
    if role in (S, W):
        public_http = str(v["DF_PUBLIC_URL"] or "").startswith("http://")
        zens_http = str(v["DF_ZENS_URL"] or "").startswith("http://")
        if public_http or zens_http:
            out.append("http_not_tls")
        if v["DF_AI_DEBUG_LOG"]:
            out.append("ai_debug_log_on")
    return out


# ---------------------------------------------------------------- 分离自检第 1、4 条(16 §4.3)


# 自检失败时输出的变量名(14 §3.6 第 8 条「日志只写检查编号与变量名」)。连接串与主程序地址的变量名
# 字面量只许出现在 config 与 store / bridge(架构守卫 pg-connect、zens-client),所以对照表放这里。
SELFCHECK_VARIABLE = {1: "ZENS_*", 2: "DF_DB_URL", 3: "DF_DB_URL", 4: "DF_ZENS_URL"}


def zens_env_present(env: Mapping[str, str]) -> bool:
    """第 1 条:进程环境里有任何 `ZENS_` 开头的变量(只看名字,不读值)。"""
    return any(name.startswith("ZENS_") for name in env)


def _host_port(url: str, default_ports: Mapping[str, int]) -> tuple[str, int] | None:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host:
        return None
    try:
        port = parts.port or default_ports.get(parts.scheme, 0)
    except ValueError:
        return None
    return host, port


def zens_url_is_db(env: Mapping[str, str]) -> bool:
    """第 4 条:`DF_ZENS_URL` 的主机与端口等于 `DF_DB_URL` 的(把主程序地址当数据库填了,或反之)。

    直接读环境而不是 Settings:自检在配置校验之前做,配置有别的错也要先给出分离结论(16 §4.3)。
    """
    zens = env.get("DF_ZENS_URL", "")
    db = env.get("DF_DB_URL", "")
    if not zens or not db:
        return False
    a = _host_port(zens, {"https": 443, "http": 80})
    b = _host_port(db, {"postgresql": 5432, "postgres": 5432})
    return a is not None and a == b
