"""功能点展开(07 §3.1–§3.3)与审计脱敏(15 §4.4)的纯函数。"""

from __future__ import annotations

import pytest

from datafoundation.audit.oplog import CHANGED, scrub
from datafoundation.tenancy.features import FEATURE_SET, FEATURES, SEED_FEATURES, expand_features


def test_sixteen_features_and_seed() -> None:
    assert len(FEATURES) == len(FEATURE_SET) == 16
    assert set(SEED_FEATURES["admin"]) == FEATURE_SET
    assert SEED_FEATURES["member"] == ("df.catalog.view",)


def test_owner_implies_everything() -> None:
    assert expand_features("owner", [], []) == FEATURE_SET


@pytest.mark.req("07:D-38")
def test_concurrent_rule_applies_only_when_nobody_holds_the_feature() -> None:
    have = expand_features("member", ["df.metric.manage"], ["df.metric.manage"])
    assert {"df.metric.certify", "df.ask.curate"} <= have
    held_elsewhere = expand_features(
        "member", ["df.metric.manage"], ["df.metric.manage", "df.metric.certify"]
    )
    assert "df.metric.certify" not in held_elsewhere
    assert "df.ask.curate" in held_elsewhere


def test_unknown_feature_names_are_dropped() -> None:
    assert expand_features("admin", ["df.catalog.view", "zens.anything"], []) == {"df.catalog.view"}


def test_audit_scrub_marks_credentials_as_changed() -> None:
    before = {"name": "erp", "config": {"host": "h", "password": "p"}, "api_key": "k"}
    assert scrub(before) == {
        "name": "erp",
        "config": {"host": "h", "password": CHANGED},
        "api_key": CHANGED,
    }
