"""Reserved local endpoint and one-use guard shape; no network."""

from __future__ import annotations

from typing import cast
from uuid import uuid4

import pytest

from datafoundation.config import Role, load_settings
from datafoundation.store import Database
from datafoundation.store.lake_prepare import LakePreparationError, _endpoint, prepare_local_lake
from tests.support.env import base_env


@pytest.mark.parametrize(
    "query",
    [
        "",
        "sslmode=prefer",
        "sslmode=require",
        "sslmode=disable&host=127.0.0.2",
        "sslmode=disable&sslmode=disable",
        "sslmode=verify-full",
    ],
)
def test_unknown_or_downgraded_tls_fail_closed(query: str) -> None:
    settings = load_settings(
        base_env(
            db_url=f"postgresql://df_app:synthetic@127.0.0.1:5432/df?{query}",
            DF_TIER="2",
            DF_JOBS_EMBEDDED="false",
        ),
        Role.WORKER,
        phase=2,
    )
    with pytest.raises(LakePreparationError, match="origin_unverified"):
        _endpoint(settings)


def test_numeric_single_loopback_and_secret_repr() -> None:
    settings = load_settings(
        base_env(
            db_url="postgresql://df_app:synthetic@127.0.0.1:5432/df?sslmode=disable",
            DF_TIER="2",
            DF_JOBS_EMBEDDED="false",
        ),
        Role.WORKER,
        phase=2,
    )
    endpoint = _endpoint(settings)
    assert endpoint.hostaddr == "127.0.0.1" and endpoint.ssl_context() is False
    assert "synthetic" not in repr(endpoint)


@pytest.mark.asyncio
async def test_default_off_and_role_gates_no_db_access() -> None:
    settings = load_settings(base_env(DF_TIER="2", DF_JOBS_EMBEDDED="false"), Role.SERVER, phase=2)
    db = cast(Database, object())
    with pytest.raises(LakePreparationError, match="disabled"):
        await prepare_local_lake(db, settings, uuid4(), intent="open")
    with pytest.raises(LakePreparationError, match="invalid_request"):
        await prepare_local_lake(
            db, settings, uuid4(), intent="initialize", reserved_native_test=True
        )
