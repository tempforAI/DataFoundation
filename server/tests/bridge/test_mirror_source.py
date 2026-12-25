"""Pure mirror read metadata and phase eligibility; no actual outbound IO."""

from typing import cast
from uuid import uuid4

import pytest

from datafoundation.bridge.client import BridgeError
from datafoundation.bridge.mirror_source import _ontology, _org_version, read_mirror_page
from datafoundation.config import Role, load_settings
from datafoundation.store import Database
from tests.support.env import base_env


def public_doc() -> dict[str, object]:
    return {
        "seq": 0,
        "at": None,
        "doc": {
            "format": 1,
            "object_types": [
                {
                    "key": "equipment",
                    "status": "active",
                    "visibility": "normal",
                    "properties": [
                        {"key": "code", "type": "text"},
                        {"key": "name", "type": "name"},
                    ],
                }
            ],
        },
    }


def test_unpublished_same_seq_still_binds_public_projection() -> None:
    first = _ontology(public_doc(), "equipment")
    assert first.seq == 0 and first.properties == {"code", "name"}
    assert _ontology(public_doc(), "equipment") == first
    second: dict[str, object] = {
        "seq": 0,
        "at": None,
        "doc": {
            "format": 1,
            "object_types": [
                {
                    "key": "equipment",
                    "status": "active",
                    "visibility": "normal",
                    "properties": [{"key": "code", "type": "text"}],
                }
            ],
        },
    }
    after = _ontology(second, "equipment")
    assert after.seq == first.seq and after.digest != first.digest
    assert after.properties == {"code"}
    assert _org_version({"authz_version": 0, "timezone": "UTC"}) == (0, "UTC")
    with pytest.raises(BridgeError):
        _ontology(public_doc(), "unknown")


@pytest.mark.asyncio
async def test_no_server_or_tier_one_read_and_bounds_before_store() -> None:
    db = cast(Database, object())
    tenant, mirror = uuid4(), uuid4()
    for role, tier in ((Role.SERVER, "2"), (Role.WORKER, "1")):
        settings = load_settings(base_env(DF_TIER=tier), role, phase=2)
        with pytest.raises(BridgeError, match="permission_denied"):
            await read_mirror_page(db, settings, tenant, mirror)
    worker = load_settings(base_env(DF_TIER="2"), Role.WORKER, phase=2)
    with pytest.raises(BridgeError, match="invalid_request"):
        await read_mirror_page(db, worker, tenant, mirror, limit=501)
