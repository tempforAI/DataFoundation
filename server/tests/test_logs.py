"""结构化日志与脱敏(14 §8.2;15 §6.1–§6.2)。"""

from __future__ import annotations

import base64
import io
import json
import logging
from collections.abc import Iterator

import pytest

from datafoundation.logs import REDACTED, bind_context, redact, redact_text, setup_logging


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


# 测试用的「密钥形态」现拼出来,不以字面量入库(17 §4.1;否则仓库自己的密钥扫描会命中)。
JWT = ".".join(_b64url(part) for part in (b'{"alg":"HS256"}', b'{"sub":"user"}', b"signature"))
PEM_BODY = _b64url(b"not a real key body")
PEM = "\n".join(("-----BEGIN RSA " + "PRIVATE KEY-----", PEM_BODY, "-----END RSA PRIVATE KEY-----"))
AWS_ID = "AKIA" + "Q" * 16


@pytest.fixture
def stream() -> Iterator[io.StringIO]:
    buffer = io.StringIO()
    root = logging.getLogger()
    saved = (list(root.handlers), root.level)
    setup_logging("server", "0.1.0", "INFO", buffer)
    try:
        yield buffer
    finally:
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])


def lines(buffer: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in buffer.getvalue().splitlines()]


@pytest.mark.req("15:D-02")
@pytest.mark.parametrize(
    ("raw", "leak"),
    [
        (f"bearer {JWT}", JWT),
        (f"key follows {PEM}", PEM_BODY),
        ("postgresql://df_app:hunter2@db:5432/df", "hunter2"),
        ("Server=x;UID=sa;PWD=hunter2;", "hunter2"),
        (f"token {AWS_ID} used", AWS_ID),
        ("sk-ant-abcdefghijklmnopqrstu", "abcdefghijklmnopqrstu"),
        ("pairing zp1_abcdefghijklmnopqrstuvwxyz234567", "zp1_abcdefghijklmnopqrstuvwxyz234567"),
    ],
)
def test_value_patterns_are_redacted(raw: str, leak: str) -> None:
    assert leak not in redact_text(raw)


def test_dsn_keeps_user_and_host_for_diagnosis() -> None:
    assert redact_text("postgresql://df_app:pw@db:5432/df") == "postgresql://df_app:***@db:5432/df"


def test_sensitive_keys_are_replaced_whole_and_recursively() -> None:
    value = {"Password": "x", "nested": {"api_key": "y", "ok": "fine"}, "list": [JWT]}
    assert redact(value) == {
        "Password": REDACTED,
        "nested": {"api_key": REDACTED, "ok": "fine"},
        "list": [REDACTED],
    }
    assert redact("plain", key="db_dsn") == REDACTED


def test_json_line_has_common_fields_and_redacts_extra_and_exceptions(stream: io.StringIO) -> None:
    log = logging.getLogger("datafoundation.test")
    with bind_context(request_id="r-1", tenant_id="t-1", unknown_field="dropped"):
        log.info("hello %s", "postgresql://u:secretpw@h/db", extra={"authorization": "Bearer x"})
        try:
            raise RuntimeError(f"connect failed {JWT}")
        except RuntimeError:
            log.exception("boom")
    first, second = lines(stream)
    assert first["msg"] == "hello postgresql://u:***@h/db"
    assert first["request_id"] == "r-1" and first["tenant_id"] == "t-1"
    assert "unknown_field" not in first
    assert first["authorization"] == REDACTED
    assert first["service"] == "server" and first["version"] == "0.1.0"
    assert str(first["ts"]).endswith("+00:00")
    assert JWT not in json.dumps(second)
    assert "RuntimeError" in str(second["exc"])


def test_context_is_restored_after_the_block(stream: io.StringIO) -> None:
    log = logging.getLogger("datafoundation.test")
    with bind_context(request_id="r-2"):
        pass
    log.warning("after")
    assert "request_id" not in lines(stream)[0]


def test_third_party_loggers_default_to_warning(stream: io.StringIO) -> None:
    logging.getLogger("asyncpg").info("driver chatter")
    logging.getLogger("uvicorn.error").warning("kept")
    assert [entry["msg"] for entry in lines(stream)] == ["kept"]
