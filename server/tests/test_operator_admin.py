"""CLI validation before database connection; real state transitions live separately."""

from __future__ import annotations

from uuid import UUID

import pytest

from datafoundation.admin import admin_main
from datafoundation.tenancy.admin_ops import OperatorError, file_quota, operator_actor


@pytest.mark.security
def test_operator_requires_explicit_confirmation_and_safe_identifier(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert operator_actor("fixture.operator", True).kind == "operator"
    for value in (None, "", "bad\nname", "sk-synthetic12345678901234567890", "a" * 101):
        with pytest.raises(OperatorError, match="operator_required"):
            operator_actor(value, True)
    with pytest.raises(OperatorError, match="confirmation_required"):
        operator_actor("fixture.operator", False)
    assert (
        admin_main(
            ["tenant", "suspend", "--tenant", str(UUID(int=1)), "--operator", "fixture.operator"]
        )
        == 1
    )
    assert capsys.readouterr().err.strip() == "tenant: confirmation_required"


@pytest.mark.parametrize(
    "value", (None, "", "-1", "0", "1.5", "1e6", "01", str(2**63), "unlimited")
)
def test_quota_finite_in_saas(value: str | None) -> None:
    with pytest.raises(OperatorError, match="invalid_file_quota"):
        file_quota(value, "saas")
    assert file_quota("1", "saas") == 1
    assert file_quota(str(2**63 - 1), "saas") == 2**63 - 1
    assert file_quota("unlimited", "single") is None
