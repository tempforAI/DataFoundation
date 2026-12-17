"""队列的纯函数部分:载荷不含机密、错误信息脱敏截断、退避表(08 §8.5、§8.7;08:S-33、S-35)。"""

from __future__ import annotations

import base64
import uuid
from datetime import timedelta

import pytest

from datafoundation.jobs.executor import BACKOFF, backoff
from datafoundation.jobs.queue import (
    MAX_ERROR_CHARS,
    Job,
    SecretInPayload,
    check_payload,
    clean_error,
)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


# 密钥形态的样例运行时拼出,不以字面量入库(17 §4.1,同 tests/test_logs.py)。
JWT = ".".join(_b64url(p) for p in (b'{"alg":"HS256"}', b'{"sub":"user"}', b"signature"))
AWS_ID = "AKIA" + "Q" * 16
PASSWORD = "hunter" + "2"
CONN = "postgresql://u:" + PASSWORD + "@db:5432/x"


@pytest.mark.req("08:S-35")
@pytest.mark.security
@pytest.mark.parametrize(
    "payload",
    [
        {"password": "x"},
        {"source": {"api_key": "x"}},
        {"auth": {"access_token": "y"}},
        {"note": CONN},
        {"items": ["ok", "Bearer " + JWT]},
        {"aws": AWS_ID},
    ],
)
def test_payload_with_secret_is_refused(payload: dict[str, object]) -> None:
    with pytest.raises(SecretInPayload) as err:
        check_payload(payload)
    # 拒绝的消息里也不带值本身
    assert PASSWORD not in str(err.value)


def test_plain_payload_passes() -> None:
    check_payload({"scheduled_at": "2026-12-16T00:00:00+00:00", "ids": [1, 2], "n": None})


@pytest.mark.req("08:S-35")
@pytest.mark.security
def test_last_error_is_redacted_cleaned_and_truncated() -> None:
    raw = "连接失败 " + CONN + "\x00 签名 " + JWT + " " + "很" * 600 + "\udcff"
    cleaned = clean_error(raw)
    assert PASSWORD not in cleaned and JWT not in cleaned
    assert "\x00" not in cleaned
    assert len(cleaned) <= MAX_ERROR_CHARS
    cleaned.encode("utf-8")  # 非法代理字符已替换,能编码


@pytest.mark.req("08:S-33")
def test_backoff_is_1_5_30_minutes() -> None:
    assert BACKOFF == (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=30))
    assert [backoff(n) for n in (1, 2, 3, 9)] == [
        timedelta(minutes=1),
        timedelta(minutes=5),
        timedelta(minutes=30),
        timedelta(minutes=30),
    ]


def test_job_is_exhausted_only_past_max_attempts() -> None:
    def job(attempts: int) -> Job:
        return Job(
            id=uuid.uuid4(),
            tenant_id=uuid.uuid4(),
            kind="audit_anchor",
            target_id=None,
            payload={},
            attempts=attempts,
            max_attempts=4,
            locked_by="h:1:a",
        )

    assert not job(4).exhausted
    assert job(5).exhausted
