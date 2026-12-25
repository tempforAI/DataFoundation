"""Platform-only rule parser, no DNS or external connection."""

from __future__ import annotations

import ipaddress
from datetime import UTC, datetime

import pytest

from datafoundation.config import Role, load_settings
from datafoundation.tenancy.admin_ops import OperatorError
from datafoundation.tenancy.egress_admin import candidate
from tests.support.clock import FrozenClock
from tests.support.env import base_env

CLOCK = FrozenClock(datetime(2026, 12, 24, tzinfo=UTC))
CONFIG = load_settings(base_env(DF_DEPLOY_MODE="saas"), Role.SERVER)


@pytest.mark.security
@pytest.mark.parametrize(
    "value",
    (
        "0.0.0.0/0",
        "127.0.0.2",
        "169.254.1.2",
        "fd00:ec2::254",
        "::ffff:127.0.0.1",
        "2002::/16",
        "100.100.100.200",
        "localhost",
        "db.invalid",
        "zens.example.test",
        "df.example.test",
        "10.0.0.3/24",
        "http://synthetic.invalid",
    ),
)
def test_egress_allow_refuses_protected_and_ambiguous(value: str) -> None:
    with pytest.raises(OperatorError, match="egress_target_refused"):
        candidate(
            CONFIG, CLOCK, kind="allow", target=value, note="fixture network", expires="2026-12-26"
        )


def test_egress_requires_reason_expiry_and_normalizes_rules() -> None:
    with pytest.raises(OperatorError, match="rule_note_expiry_required"):
        candidate(CONFIG, CLOCK, kind="allow", target="10.0.0.0/24", note=None, expires=None)
    for value in ("2026-12-24", "2026-12-23", "2026-13-01", "20261226"):
        with pytest.raises(OperatorError, match="invalid_rule_expiry"):
            candidate(
                CONFIG,
                CLOCK,
                kind="allow",
                target="10.0.0.0/24",
                note="private network",
                expires=value,
            )
    with pytest.raises(OperatorError, match="invalid_rule_note"):
        candidate(
            CONFIG,
            CLOCK,
            kind="allow",
            target="10.0.0.0/24",
            note="password=secret",
            expires="2026-12-26",
        )
    permitted = candidate(
        CONFIG,
        CLOCK,
        kind="allow",
        target="10.0.0.0/24",
        note="private network",
        expires="2026-12-26",
    )
    assert permitted.network == ipaddress.ip_network("10.0.0.0/24") and permitted.host is None
    limited = candidate(
        CONFIG, CLOCK, kind="restrict", target="DATA.synthetic.invalid.", note=None, expires=None
    )
    assert limited.host == "data.synthetic.invalid" and limited.expires_at is None
    with pytest.raises(OperatorError, match="egress_platform_only"):
        candidate(
            load_settings(base_env(), Role.SERVER),
            CLOCK,
            kind="restrict",
            target="data.synthetic.invalid",
            note=None,
            expires=None,
        )
