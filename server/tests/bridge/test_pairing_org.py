"""Manifest, response and snapshot contract boundary regression."""

from __future__ import annotations

import copy
from typing import Any
from uuid import uuid4

import pytest

from datafoundation.bridge.manifest import SCOPES, manifest
from datafoundation.bridge.org_snapshot import SnapshotError, parse_pages
from datafoundation.bridge.pairing import PairingError, parse_pair_result
from datafoundation.config import Role, load_settings
from tests.support.env import base_env


def pair_result() -> dict[str, Any]:
    from datafoundation.bridge.paths import AUTHORIZE_PAGE, OPEN_API_PREFIX, Endpoint

    return {
        "client_id": str(uuid4()),
        "client_secret": "zcs_" + "a" * 43,
        "issuer": "zens",
        "protocol_version": "1.0",
        "timezone": "UTC",
        "scopes": {"requested": list(SCOPES), "allowed": list(SCOPES)},
        "endpoints": {
            "token": Endpoint.OAUTH_EXCHANGE.value,
            "jwks": Endpoint.JWKS.value,
            "userinfo": Endpoint.USERINFO.value,
            "authorize_page": AUTHORIZE_PAGE,
            "open_api": OPEN_API_PREFIX,
        },
        "installations": [
            {
                "tenant_id": str(uuid4()),
                "installation_id": str(uuid4()),
                "service_account_id": str(uuid4()),
                "status": "active",
                "key": "df",
                "scopes": list(SCOPES),
            }
        ],
        "manifest_warnings": [],
    }


def test_manifest_is_generated_from_configuration() -> None:
    settings = load_settings(
        base_env(DF_PUBLIC_URL="https://public.test", DF_CALLBACK_URL="http://backend.test"),
        Role.SERVER,
    )
    document = manifest(settings)
    assert document["protocol"] == {"min": "1.0", "max": "1.0"}
    assert document["base_url"] == "http://backend.test"
    assert document["sso"]["redirect_uris"] == ["https://public.test/sso/callback"]
    assert document["scopes"] == list(SCOPES)
    assert parse_pair_result(pair_result()).timezone == "UTC"


@pytest.mark.parametrize(
    "field,value",
    [
        ("client_id", "bad"),
        ("client_secret", "bad"),
        ("issuer", "other"),
        ("protocol_version", "2.0"),
        ("timezone", "invalid/zone"),
        ("endpoints", {}),
        ("scopes", {"requested": [], "allowed": []}),
        ("installations", [{}]),
    ],
)
def test_pair_result_rejects_bad_contract(field: str, value: Any) -> None:
    result = pair_result()
    result[field] = value
    with pytest.raises(PairingError):
        parse_pair_result(result)


def org_page() -> dict[str, Any]:
    return {
        "authz_version": 4,
        "timezone": "UTC",
        "generated_at": "2026-12-24T00:00:00Z",
        "departments": [],
        "roles": [
            {
                "key": "member",
                "name": "Member",
                "builtin": "member",
                "description": "",
                "features": [],
            }
        ],
        "members": {
            "items": [
                {
                    "id": str(uuid4()),
                    "name": "Member",
                    "email": "",
                    "status": "active",
                    "identity": "member",
                    "department_id": None,
                    "roles": ["member"],
                }
            ],
            "total": 1,
            "limit": 1000,
            "offset": 0,
        },
    }


def test_org_snapshot_rejects_incomplete_or_wrong_version() -> None:
    page = org_page()
    parsed = parse_pages([page])
    assert parsed.version == 4 and len(parsed.members) == len(parsed.member_roles) == 1
    other = copy.deepcopy(page)
    other["members"]["total"] = 2
    other["members"]["limit"] = 1
    with pytest.raises(SnapshotError):
        parse_pages([other])
    second = copy.deepcopy(other)
    second["members"]["offset"] = 1
    second["authz_version"] = 5
    with pytest.raises(SnapshotError):
        parse_pages([other, second])
    second["authz_version"] = 4
    with pytest.raises(SnapshotError):
        parse_pages([other, second])  # duplicate UUID
    second["members"]["items"][0]["id"] = str(uuid4())
    assert len(parse_pages([other, second]).members) == 2


def test_org_department_reference_and_invalid_values() -> None:
    page = org_page()
    dept = str(uuid4())
    page["departments"] = [
        {
            "id": dept,
            "parent_id": None,
            "name": "Department",
            "code": "D",
            "leader_id": None,
            "sort": 0,
        }
    ]
    page["members"]["items"][0]["department_id"] = dept
    snapshot = parse_pages([page])
    assert len(snapshot.departments) == 1
    page["departments"].append(page["departments"][0])
    with pytest.raises(SnapshotError):
        parse_pages([page])
    page["departments"].pop()
    page["members"]["items"][0]["department_id"] = str(uuid4())
    with pytest.raises(SnapshotError):
        parse_pages([page])
    page["members"]["items"][0]["department_id"] = None
    page["timezone"] = "not-a-timezone"
    with pytest.raises(SnapshotError):
        parse_pages([page])


def test_duplicate_installation_or_account_across_tenants_rejected() -> None:
    from datafoundation.bridge.pairing import parse_installations

    rows = pair_result()["installations"]
    for field in ("installation_id", "service_account_id"):
        second = rows[0] | {
            "tenant_id": str(uuid4()),
            "installation_id": str(uuid4()),
            "service_account_id": str(uuid4()),
            field: rows[0][field],
        }
        with pytest.raises(PairingError):
            parse_installations([rows[0], second], tuple(SCOPES))


def test_org_snapshot_accepts_full_builtin_role_metadata_only() -> None:
    page = org_page()
    page["roles"].append(
        {
            "key": "external",
            "name": "External",
            "builtin": "external",
            "description": "",
            "features": [],
        }
    )
    result = parse_pages([page])
    assert ("external", "External", True, "", []) in result.roles
    assert all(role != "external" for _, role in result.member_roles)
    page["members"]["items"][0]["roles"].append("external")
    with pytest.raises(SnapshotError):
        parse_pages([page])
    page["members"]["items"][0]["roles"].remove("external")
    page["members"]["items"][0]["identity"] = "external"
    with pytest.raises(SnapshotError):
        parse_pages([page])
    page["members"]["items"][0]["identity"] = "member"
    page["roles"][-1]["key"] = "pretend_external"
    with pytest.raises(SnapshotError):
        parse_pages([page])


def test_org_department_nullable_wire_code_is_missing_not_literal_null() -> None:
    page = org_page()
    page["departments"] = [
        {
            "id": str(uuid4()),
            "parent_id": None,
            "name": "No code",
            "code": None,
            "leader_id": None,
            "sort": 0,
        }
    ]
    assert parse_pages([page]).departments[0][3] == ""
    page["departments"][0]["code"] = 1
    with pytest.raises(SnapshotError):
        parse_pages([page])
    del page["departments"][0]["code"]
    with pytest.raises(SnapshotError):
        parse_pages([page])
