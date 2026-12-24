"""结构化日志与统一脱敏过滤器。

依据:14 §8.2、《15》§6.1–§6.2、06 §9.5。

- 一行一条 JSON 写标准输出;公共字段 `ts level logger msg request_id zens_request_id tenant_id
  user_id channel job_id job_kind service version`。上下文字段经 `contextvars` 传递(`bind_context`),
  请求中间件、任务执行器各自绑定,业务代码只写 `log.info("msg", extra={...})`。
- 脱敏两道:**按键名**(不区分大小写,包含即命中)把值写成 `***`;**按值形态**扫描 JWT 三段式、
  PEM 私钥头、`://user:pass@`、`password=`、`PWD=`、云密钥前缀。异常文本同样先过过滤器。
- 第三方库缺省 `WARNING`(15 §6.2 第 2 条)。
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
import traceback
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, TextIO

REDACTED = "***"
# 15 §6.2 第 1 条的键名清单(包含即命中)。
SENSITIVE_KEYS = (
    "password",
    "passwd",
    "secret",
    "token",
    "authorization",
    "api_key",
    "apikey",
    "client_secret",
    "access_token",
    "cookie",
    "set-cookie",
    "app_key",
    "credential",
    "private_key",
    "dsn",
)
_VALUE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # JWT 三段式(头部总以 eyJ 开头:base64url 的 '{"')
    (re.compile(r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"), REDACTED),
    # PEM 私钥块(整块)与孤立的私钥头
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|$)", re.S
        ),
        REDACTED,
    ),
    # 连接串里的口令:scheme://user:pass@host → scheme://user:***@host(15 §6.1 连接串一行)
    (re.compile(r"(?P<head>[a-zA-Z][a-zA-Z0-9+.-]*://[^:/@\s]*:)[^@\s]*@"), r"\g<head>***@"),
    # key=value 形态的口令(ODBC/libpq 关键字串、查询串)
    (re.compile(r"(?i)\b(password|passwd|pwd)=([^;&\s]+)"), r"\1=***"),
    # 云厂商密钥前缀:AWS、阿里云、OpenAI/Anthropic、GitHub、Slack、Google
    (re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b"), REDACTED),
    (re.compile(r"\bLTAI[0-9A-Za-z]{12,30}\b"), REDACTED),
    (re.compile(r"\bsk-(ant-)?[A-Za-z0-9_-]{16,}"), REDACTED),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), REDACTED),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), REDACTED),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"), REDACTED),
    # 03 §1.2 的配对码
    (re.compile(r"\bzp1_[a-z2-7]{32}\b"), REDACTED),
)

CONTEXT_FIELDS = (
    "request_id",
    "zens_request_id",
    "tenant_id",
    "user_id",
    "channel",
    "job_id",
    "job_kind",
)
_EMPTY: Mapping[str, str] = MappingProxyType({})
_CONTEXT: contextvars.ContextVar[Mapping[str, str]] = contextvars.ContextVar(
    "df_log_context", default=_EMPTY
)
# LogRecord 自带属性;extra 里其余键都作为结构化字段输出。
_RECORD_ATTRS = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName"}
THIRD_PARTY = (
    "uvicorn",
    "uvicorn.error",
    "uvicorn.access",
    "asyncpg",
    "httpx",
    "httpcore",
    "fastapi",
)


def _key_is_sensitive(key: str) -> bool:
    lowered = key.lower()
    return any(word in lowered for word in SENSITIVE_KEYS)


def redact_text(text: str) -> str:
    for pattern, replacement in _VALUE_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def redact(value: Any, key: str = "") -> Any:
    """递归脱敏:按键名整值替换,按值形态替换子串。"""
    if key and _key_is_sensitive(key):
        return REDACTED
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {str(k): redact(v, str(k)) for k, v in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [redact(v) for v in value]
    if value is None or isinstance(value, bool | int | float):
        return value
    return redact_text(str(value))


@contextmanager
def bind_context(**fields: str | None) -> Iterator[None]:
    """在当前上下文(请求、任务)里附加日志公共字段;退出时恢复。"""
    current = dict(_CONTEXT.get())
    current.update({k: v for k, v in fields.items() if v is not None and k in CONTEXT_FIELDS})
    token = _CONTEXT.set(current)
    try:
        yield
    finally:
        _CONTEXT.reset(token)


def context_value(name: str) -> str | None:
    return _CONTEXT.get().get(name)


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str, version: str) -> None:
        super().__init__()
        self.service = service
        self.version = version

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": redact_text(record.getMessage()),
        }
        entry.update(_CONTEXT.get())
        for key, value in vars(record).items():
            if key not in _RECORD_ATTRS and not key.startswith("_"):
                entry[key] = redact(value, key)
        if record.exc_info:
            entry["exc"] = redact_text("".join(traceback.format_exception(*record.exc_info)))
        entry["service"] = self.service
        entry["version"] = self.version
        return json.dumps(entry, ensure_ascii=False, default=str, separators=(",", ":"))


def setup_logging(
    service: str, version: str, level: str = "INFO", stream: TextIO | None = None
) -> logging.Handler:
    """进程启动时调用一次:根记录器只挂一个 JSON 处理器;第三方库压到 WARNING。"""
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter(service, version))
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level)
    for name in THIRD_PARTY:
        third = logging.getLogger(name)
        third.setLevel(logging.WARNING)
        third.handlers.clear()
        third.propagate = True
    return handler
