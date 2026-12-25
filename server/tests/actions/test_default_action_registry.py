from __future__ import annotations

from typing import cast

import pytest

from datafoundation.config import Role, load_settings
from datafoundation.jobs.runtime import build_registry
from datafoundation.store import Database
from tests.support.env import base_env


@pytest.mark.req("08:S-10")
def test_action_registry_only_when_real_db_dependency_is_supplied() -> None:
    settings = load_settings(base_env(), Role.WORKER)
    previous = build_registry(settings)
    assert "action_execute" not in previous.kinds()
    # The real runtime supplies its already-open DB. Registry construction
    # itself must not access I/O; all dispatch authorization occurs per job.
    wired = build_registry(settings, db=cast(Database, object()))
    assert set(wired.kinds()) == set(previous.kinds()) | {
        "action_execute",
        "action_expire",
        "ai_catalog",
    }
    assert {"action_execute", "action_expire", "ai_catalog"}.issubset(
        wired.claimable(embedded=True)
    )
    assert "file_ingest" not in wired.claimable(embedded=True)
