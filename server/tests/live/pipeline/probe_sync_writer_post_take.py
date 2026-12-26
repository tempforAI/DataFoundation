"""Explicit one-test subprocess probe, excluded from normal test discovery."""

import os
from pathlib import Path

import pytest

from datafoundation.config import Secret
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.source import PostgresConfig
from tests.live.connect.test_postgres_probe import target  # noqa: F401
from tests.live.pipeline.test_sync_writer_receipt import (
    test_actual_reserved_initial_writer_c_close_receipt as _run_receipt_case,
)
from tests.support.metadb import MetaDb

pytestmark = [pytest.mark.live, pytest.mark.security]


def test_post_take_unknown_isolated(
    target: tuple[PostgresConfig, Secret, EgressPolicy, str, str],  # noqa: F811
    migrated_db: MetaDb,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    # Deliberately leaves process-local product charges quarantined. This
    # must be the only test in its own bounded OS process/own SSL PG cluster.
    assert os.environ.get("DF_TEST_POST_TAKE_ISOLATED") == "1"
    assert len(request.session.items) == 1
    _run_receipt_case(target, migrated_db, monkeypatch, tmp_path, "owned_post_take_unknown")
