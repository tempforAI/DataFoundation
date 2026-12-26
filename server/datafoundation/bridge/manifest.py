"""Phase-one extension manifest, generated from trusted deployment configuration."""

from __future__ import annotations

from typing import Any

import datafoundation
from datafoundation.config import Settings

PROTOCOL_VERSION = "1.0"
MCP_VERSION = "2025-06-18"
EXTENSION_KEY = "df"
SCOPES = (
    "openid",
    "org.read",
    "ontology.read",
    "records.read",
    "records.write",
    "authz.check",
    "agent.tools",
    "agent.actions",
    "app.menu",
)


def manifest(settings: Settings) -> dict[str, Any]:
    public = str(settings.public_url).rstrip("/")
    callback = str(settings.callback_url).rstrip("/")
    return {
        "schema": "zens-extension-manifest/1",
        "key": EXTENSION_KEY,
        "name": "数据基座",
        "description": "连接客户数据源、留存、指标、智能问数",
        "version": datafoundation.__version__,
        "protocol": {"min": PROTOCOL_VERSION, "max": PROTOCOL_VERSION},
        "base_url": callback,
        "web_origin": public,
        "sso": {
            "redirect_uris": [public + "/sso/callback"],
            "initiate_login_uri": public + "/sso/initiate",
        },
        "menu_entries": [
            {"key": "main", "label": "数据基座", "icon": "appstore", "url": public + "/app/"}
        ],
        "scopes": list(SCOPES),
    }
