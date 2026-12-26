"""配置模型与启动校验(14 §3.2、§3.6;16 §4.3 第 1、4 条;15 D-02)。"""

from __future__ import annotations

import base64

import pytest

from datafoundation.config import (
    ConfigError,
    Problem,
    Role,
    Secret,
    load_settings,
    zens_env_present,
    zens_url_is_db,
)
from tests.support.env import base_env, random_key


def problems(env: dict[str, str], role: Role = Role.SERVER, phase: int = 1) -> set[Problem]:
    with pytest.raises(ConfigError) as info:
        load_settings(env, role, phase=phase)
    return set(info.value.problems)


def test_base_env_is_valid_and_typed() -> None:
    settings = load_settings(base_env(), Role.SERVER)
    assert settings.tier == 1
    assert settings.deploy_mode == "single"
    assert settings.db_pool_size == 10
    assert load_settings(base_env(), Role.WORKER).db_pool_size == 5
    assert settings.zens_web_url == "https://zens.example.test"  # 缺省取 DF_ZENS_URL
    assert settings.callback_url == "https://df.example.test"
    assert settings.warnings == ()


@pytest.mark.req("14:14-08")
@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"DF_TIER": ""}, Problem("DF_TIER", "missing")),  # 1
        ({"DF_DB_POOL_SIZE": "500"}, Problem("DF_DB_POOL_SIZE", "invalid")),  # 2
        ({"DF_TIER": "3"}, Problem("DF_TIER", "tier_not_available")),  # 3
        (
            {"DF_TIER": "2", "DF_JOBS_EMBEDDED": "true"},
            Problem("DF_JOBS_EMBEDDED", "tier_conflict"),
        ),
        ({"DF_LAKE_STORAGE": "s3"}, Problem("DF_LAKE_STORAGE", "tier_conflict")),  # 4
        ({"DF_RELAY_DIAL_ADDR": "relay:8702"}, Problem("DF_RELAY_DIAL_ADDR", "tier_conflict")),
        (
            {"DF_DEPLOY_MODE": "saas", "DF_PUBLIC_URL": "http://df.example.test"},
            Problem("DF_PUBLIC_URL", "saas_forbidden"),
        ),  # 5
        (
            {"DF_DEPLOY_MODE": "saas", "DF_LOG_LEVEL": "DEBUG"},
            Problem("DF_LOG_LEVEL", "saas_forbidden"),
        ),
        (
            {"DF_EGRESS_ALLOW": "127.0.0.0/8"},
            Problem("DF_EGRESS_ALLOW", "egress_allow_forbidden"),
        ),  # 6
        ({"DF_EGRESS_ALLOW": "db.invalid"}, Problem("DF_EGRESS_ALLOW", "egress_allow_forbidden")),
        ({"DF_LLM_PROVIDER": "anthropic"}, Problem("DF_LLM_API_KEY", "ai_config_missing")),  # 12
        (
            {"DF_ZENS_URL": "http://zens.example.test"},
            Problem("DF_ZENS_URL", "zens_url_not_https"),
        ),  # 13
        ({"DF_MASTER_KEY": "not-base64"}, Problem("DF_MASTER_KEY", "invalid")),  # 15 D-02
        ({"DF_MASTER_KEY": ""}, Problem("DF_MASTER_KEY", "missing")),
    ],
)
def test_each_rule_has_a_counterexample(change: dict[str, str], expected: Problem) -> None:
    assert expected in problems(base_env(**change))


def test_rule_4a_tier3_overlay_needs_relay_settings() -> None:
    found = problems(base_env(DF_TIER="3", DF_RELAY_DIAL_ADDR="relay:8702"), phase=4)
    assert Problem("DF_RELAY_PUBLIC_URL", "missing") in found
    assert Problem("DF_RELAY_INTERNAL_KEY", "missing") in found
    key = random_key()
    same = base_env(DF_MASTER_KEY=key, DF_RELAY_INTERNAL_KEY=key)
    assert Problem("DF_RELAY_INTERNAL_KEY", "invalid") in problems(same)


def test_all_problems_are_listed_at_once() -> None:
    found = problems(base_env(DF_TIER="", DF_PUBLIC_URL="", DF_LOG_LEVEL="loud"))
    assert {p.var for p in found} == {"DF_TIER", "DF_PUBLIC_URL", "DF_LOG_LEVEL"}


@pytest.mark.req("15:D-02")
def test_errors_name_variables_but_never_values() -> None:
    key = base64.b64encode(b"value-of-the-wrong-length").decode()  # 合法 Base64,长度不对
    with pytest.raises(ConfigError) as info:
        load_settings(base_env(DF_MASTER_KEY=key, DF_DB_URL="mysql://u:pw@h/db"), Role.SERVER)
    text = str(info.value)
    assert "DF_MASTER_KEY" in text and "DF_DB_URL" in text
    assert key not in text and "pw" not in text


def test_secrets_do_not_leak_through_repr() -> None:
    settings = load_settings(base_env(), Role.SERVER)
    assert repr(settings.master_key) == "Secret(***)"
    assert "x@db.invalid" not in repr(settings)
    assert isinstance(settings.db_url, Secret)


def test_role_scoped_variables_are_ignored_for_other_roles() -> None:
    # DF_WORKER_CONCURRENCY 只属于 df-worker;df-server 读到非法值也不报
    load_settings(base_env(DF_WORKER_CONCURRENCY="999"), Role.SERVER)
    assert Problem("DF_WORKER_CONCURRENCY", "invalid") in problems(
        base_env(DF_WORKER_CONCURRENCY="999"), Role.WORKER
    )


def test_http_in_single_mode_is_a_warning_not_a_failure() -> None:
    env = base_env(DF_PUBLIC_URL="http://df.example.test", DF_ZENS_URL="http://127.0.0.1:8000")
    assert load_settings(env, Role.SERVER).warnings == ("http_not_tls",)
    debug = load_settings(base_env(DF_AI_DEBUG_LOG="true"), Role.SERVER)
    assert debug.warnings == ("ai_debug_log_on",)


@pytest.mark.req("16:16-04")
def test_selfcheck_1_zens_variables() -> None:
    assert zens_env_present({"ZENS_DATABASE_URL": "x"})
    assert not zens_env_present({"DF_ZENS_URL": "https://zens.example.test", "PATH": "/bin"})


@pytest.mark.req("16:16-04")
def test_selfcheck_4_zens_url_equals_db_address() -> None:
    assert zens_url_is_db(base_env(DF_ZENS_URL="http://db.invalid:5432"))
    assert zens_url_is_db(
        base_env(
            DF_ZENS_URL="https://pg.example.test",
            DF_DB_URL="postgresql://a:b@pg.example.test:443/x",
        )
    )
    assert not zens_url_is_db(base_env())
    assert not zens_url_is_db(base_env(DF_ZENS_URL="https://db.invalid"))  # 443 ≠ 5432


def test_worker_callback_url_uses_same_explicit_pairing_origin() -> None:
    env = base_env(DF_CALLBACK_URL="http://10.0.0.8:8700")
    assert load_settings(env, Role.SERVER).callback_url == "http://10.0.0.8:8700"
    assert load_settings(env, Role.WORKER).callback_url == "http://10.0.0.8:8700"
    assert load_settings(base_env(), Role.WORKER).callback_url == "https://df.example.test"
    assert Problem("DF_CALLBACK_URL", "invalid") in problems(
        base_env(DF_CALLBACK_URL="http://example.test/path"), Role.WORKER
    )


@pytest.mark.parametrize("role", [Role.SERVER, Role.WORKER])
def test_schedule_interval_is_same_validated_config_for_server_and_worker(role: Role) -> None:
    assert load_settings(base_env(), role).values["DF_SCHEDULE_MIN_INTERVAL_SECONDS"] == 60
    assert (
        load_settings(base_env(DF_DEPLOY_MODE="saas"), role).values[
            "DF_SCHEDULE_MIN_INTERVAL_SECONDS"
        ]
        == 300
    )
    assert (
        load_settings(base_env(DF_SCHEDULE_MIN_INTERVAL_SECONDS="120"), role).values[
            "DF_SCHEDULE_MIN_INTERVAL_SECONDS"
        ]
        == 120
    )
    for value in ("59", "86401", "bad"):
        assert Problem("DF_SCHEDULE_MIN_INTERVAL_SECONDS", "invalid") in problems(
            base_env(DF_SCHEDULE_MIN_INTERVAL_SECONDS=value), role
        )
