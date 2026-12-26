from __future__ import annotations

import pytest

from datafoundation.config import Role, Settings, load_settings
from datafoundation.jobs.runtime import build_registry
from tests.support.env import base_env


@pytest.mark.req("08:S-10")
@pytest.mark.parametrize("role", [Role.SERVER, Role.WORKER])
def test_default_registry_keeps_maintenance_and_embedded_filters(role: Role) -> None:
    settings = load_settings(base_env(), role)
    one = build_registry(settings)
    assert set(one.kinds()) == {
        "audit_anchor",
        "audit_verify",
        "retention_cleanup",
        "source_discovery",
        "file_ingest",
    }
    assert set(one.claimable(embedded=True)) == set(one.kinds()) - {"file_ingest"}
    two = build_registry(Settings(role, {**settings.values, "DF_TIER": 2}))
    assert set(two.kinds()) == set(one.kinds()) - {"file_ingest"}
