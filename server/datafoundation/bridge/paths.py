"""Only public extension-facing ZenS paths (03 §1.3, 16:SEP-1.7)."""

import re
from enum import StrEnum


class Endpoint(StrEnum):
    JWKS = "/api/v1/oauth/jwks"
    OAUTH_EXCHANGE = "/api/v1/oauth/token"
    USERINFO = "/api/v1/oauth/userinfo"
    PAIR = "/api/v1/open/pair"
    MANIFEST = "/api/v1/open/manifest"
    INSTALLATIONS = "/api/v1/open/installations"
    ROTATE_CREDENTIAL = "/api/v1/open/client-secret/rotate"
    ORG_SNAPSHOT = "/api/v1/open/org/snapshot"
    ORG_VERSION = "/api/v1/open/org/version"
    RECORD_CHANGES = "/api/v1/open/records/changes"
    AUTHZ_VISIBLE = "/api/v1/open/authz/visible"
    ONTOLOGY = "/api/v1/open/ontology"
    RECORD_UPSERT = "/api/v1/open/object-types/{object_key}/records/upsert"
    TOOLS_CHANGED = "/api/v1/open/tools/changed"


AUTHORIZE_PAGE = "/oauth/authorize"

OPEN_API_PREFIX = "/api/v1/open"


def record_upsert_path(object_key: str) -> str:
    """03 §8.3 / main contract §4.2: exactly a registered object type key."""
    if (
        not isinstance(object_key, str)
        or len(object_key) > 64
        or not re.fullmatch(r"[a-z][a-z0-9]*(_[a-z0-9]+)*", object_key)
        or object_key.startswith("sys_")
    ):
        raise ValueError("invalid object key")
    return Endpoint.RECORD_UPSERT.value.format(object_key=object_key)


def valid_record_match(value: str) -> bool:
    return value == "$identity" or (
        isinstance(value, str)
        and len(value) <= 64
        and bool(re.fullmatch(r"[a-z][a-z0-9]*(_[a-z0-9]+)*", value))
    )
