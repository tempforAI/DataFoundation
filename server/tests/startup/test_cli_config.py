"""入口的启动校验(14-08、15 D-02、16-04):子进程真实退出码;输出只有变量名与原因,没有值。

需要连库或看磁盘的第 7–11 条在 `tests/live/metadb/test_startup.py`。
"""

from __future__ import annotations

import pytest

from tests.support.env import base_env
from tests.support.proc import run_entry

SECRET_MARK = "pw-must-not-leak"  # noqa: S105 — 用来检查输出里不出现值的标记


@pytest.mark.req("14:14-08")
@pytest.mark.parametrize("role", ["server", "worker"])
@pytest.mark.parametrize(
    ("change", "line"),
    [
        ({"DF_DEPLOY_MODE": ""}, "DF_DEPLOY_MODE: missing"),
        ({"DF_PUBLIC_URL": f"https://{SECRET_MARK}/x"}, "DF_PUBLIC_URL: invalid"),
        ({"DF_TIER": "3"}, "DF_TIER: tier_not_available"),
        ({"DF_LAKE_STORAGE": "s3"}, "DF_LAKE_STORAGE: tier_conflict"),
        ({"DF_DEPLOY_MODE": "saas", "DF_AI_DEBUG_LOG": "true"}, "DF_AI_DEBUG_LOG: saas_forbidden"),
        ({"DF_EGRESS_ALLOW": "169.254.169.254"}, "DF_EGRESS_ALLOW: egress_allow_forbidden"),
        ({"DF_LLM_PROVIDER": "openai_compatible"}, "DF_LLM_BASE_URL: ai_config_missing"),
        ({"DF_ZENS_URL": "http://zens.example.test"}, "DF_ZENS_URL: zens_url_not_https"),
        ({"DF_MASTER_KEY": SECRET_MARK}, "DF_MASTER_KEY: invalid"),
    ],
)
def test_config_rule_exits_non_zero_with_name_and_reason_only(
    role: str, change: dict[str, str], line: str
) -> None:
    env = base_env(DF_DB_URL=f"postgresql://df_app:{SECRET_MARK}@db.invalid:5432/df", **change)
    outcome = run_entry(role, env)
    assert outcome.code == 1
    assert line in outcome.stderr.splitlines()
    assert SECRET_MARK not in outcome.output
    assert env["DF_MASTER_KEY"] not in outcome.output


@pytest.mark.req("16:16-04")
@pytest.mark.req("16:SEP-2.3")
@pytest.mark.parametrize("role", ["server", "worker"])
def test_selfcheck_1_zens_variable_in_environment_exits_78(role: str) -> None:
    env = base_env(ZENS_DATABASE_URL=f"postgresql://zens:{SECRET_MARK}@postgres:5432/zens")
    outcome = run_entry(role, env)
    assert outcome.code == 78
    assert "startup_selfcheck_failed check=1" in outcome.stderr
    assert SECRET_MARK not in outcome.output and "postgres:5432" not in outcome.output


@pytest.mark.req("16:16-04")
@pytest.mark.parametrize("role", ["server", "worker"])
def test_selfcheck_4_zens_url_pointing_at_the_database_exits_78(role: str) -> None:
    env = base_env(
        DF_DB_URL=f"postgresql://df_app:{SECRET_MARK}@pg.example.test:5432/df",
        DF_ZENS_URL="http://pg.example.test:5432",
    )
    outcome = run_entry(role, env)
    assert outcome.code == 78
    assert "startup_selfcheck_failed check=4" in outcome.stderr
    assert SECRET_MARK not in outcome.output and "pg.example.test" not in outcome.output


@pytest.mark.req("14:14-08")
def test_unreachable_database_exits_non_zero_without_address() -> None:
    # 第 7 条 db_unreachable:没有任何服务监听的本机端口
    env = base_env(DF_DB_URL=f"postgresql://df_app:{SECRET_MARK}@127.0.0.1:9/df")
    outcome = run_entry("server", env)
    assert outcome.code == 1
    assert "DF_DB_URL: db_unreachable" in outcome.stderr.splitlines()
    assert SECRET_MARK not in outcome.output and "127.0.0.1:9" not in outcome.output
