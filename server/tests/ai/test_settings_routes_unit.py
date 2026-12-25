from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from datafoundation.ai.settings_routes import (
    MAX_SAFE_TOKENS,
    AiSettingsPatch,
    _count,
    _updated,
    _view,
)
from datafoundation.api.errors import ApiError
from datafoundation.config import Role, load_settings
from tests.support.env import base_env


def test_patch_preserves_unrelated_future_flags_no_null_or_precision_loss() -> None:
    old: dict[str, Any] = {
        "features": {"catalog": True, "future": True},
        "monthly_token_limit": 5,
        "user_daily_token_limit": 6,
        "samples_to_model": False,
    }
    new = _updated(old, AiSettingsPatch(features={"connect": True}, monthly_token_limit=0))
    assert new["features"] == {"catalog": True, "future": True, "connect": True}
    assert old["features"] == {"catalog": True, "future": True}
    view = _view(new, load_settings(base_env(DF_LLM_MODEL="possible user set name"), Role.SERVER))
    assert (
        view.model == "fake-rules-v1" and len(view.features) == 8 and view.features["ask"] is False
    )
    for patch in (
        AiSettingsPatch(features=None),
        AiSettingsPatch(monthly_token_limit=-1),
        AiSettingsPatch(user_daily_token_limit=MAX_SAFE_TOKENS + 1),
    ):
        with pytest.raises(ApiError, match="ai_settings_invalid"):
            _updated(old, patch)
    assert _count(Decimal(123)) == 123
    for number in (True, -1, MAX_SAFE_TOKENS + 1, Decimal("1.5"), "1"):
        with pytest.raises(ApiError, match="ai_settings_invalid"):
            _count(number)
