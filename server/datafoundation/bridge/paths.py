"""Only public extension-facing ZenS paths (03 §1.3, 16:SEP-1.7)."""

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


AUTHORIZE_PAGE = "/oauth/authorize"

OPEN_API_PREFIX = "/api/v1/open"
