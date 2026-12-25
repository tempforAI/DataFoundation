from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

import pytest

from datafoundation.ai.connect_api import (
    extract_api,
    fake_candidate_metadata,
    merge_metadata,
    trial_read,
)
from datafoundation.ai.errors import AiError
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.http.spec import validate_spec

BASE = "https://reviewed.example.test/v1"
SCHEMA = {
    "type": "object",
    "properties": {
        "data": {
            "type": "object",
            "properties": {
                "items": {"type": "array", "items": {"$ref": "#/components/schemas/Item"}},
                "totalPages": {"type": "integer"},
            },
        }
    },
}
DOC: dict[str, Any] = {
    "openapi": "3.0.3",
    "servers": [{"url": "https://attacker.example.test"}],
    "components": {
        "schemas": {
            "Item": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "assetName": {"type": "string"},
                    "customer": {"type": "object", "properties": {"name": {"type": "string"}}},
                },
            }
        },
        "securitySchemes": {"API": {"type": "apiKey", "in": "header", "name": "X-API-Key"}},
    },
    "paths": {
        "/assets": {
            "get": {
                "operationId": "listAssets",
                "summary": "设备列表",
                "parameters": [
                    {"name": "pageNum", "in": "query", "schema": {"type": "integer"}},
                    {"name": "pageSize", "in": "query", "schema": {"type": "integer"}},
                    {
                        "name": "status",
                        "in": "query",
                        "schema": {"type": "string", "enum": ["active", "offline"]},
                    },
                    {
                        "name": "Authorization",
                        "in": "header",
                        "schema": {"type": "string", "default": "DO-NOT-COPY"},
                    },
                ],
                "responses": {"200": {"content": {"application/json": {"schema": SCHEMA}}}},
            }
        },
        "/assets/{id}": {
            "get": {
                "operationId": "assetById",
                "parameters": [
                    {"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}
                ],
                "responses": {
                    "200": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {"id": {"type": "integer"}},
                                    },
                                }
                            }
                        }
                    }
                },
            }
        },
        "/orders": {"post": {"operationId": "createOrder"}},
        "/query": {"post": {"operationId": "queryOrders", "x-df-read": True}},
        "https://attacker.example.test/wrong": {"get": {"operationId": "evil"}},
    },
}


def test_openapi_relative_paths_fields_and_auth() -> None:
    draft = extract_api(json.dumps(DOC), BASE, auth_type="auto")
    spec = draft.spec
    validate_spec(spec)
    assert spec["base_url"] == BASE and "attacker" not in json.dumps(spec)
    assert spec["auth"] == {
        "type": "api_key",
        "in": "header",
        "name": "X-API-Key",
        "secret": "api_key",
    }
    endpoints = {ep["key"]: ep for ep in spec["read_endpoints"]}
    assert set(endpoints) == {"list_assets", "asset_by_id", "query_orders"}
    assets = endpoints["list_assets"]
    assert assets["records_path"] == "$.data.items"
    assert assets["pagination"] == {
        "type": "page",
        "page_param": "pageNum",
        "size_param": "pageSize",
        "size": 10,
        "total_pages_path": "$.data.totalPages",
    }
    assert assets["query"] == {"status": "{{params.status}}"}
    assert {f["name"] for f in assets["fields"]} == {"id", "asset_name", "customer__name"}
    assert endpoints["asset_by_id"]["path"] == "/assets/{{params.id}}"
    assert endpoints["query_orders"]["safe"] is False
    assert not endpoints["query_orders"]["realtime"]["enabled"]
    assert "DO-NOT-COPY" not in json.dumps(spec)
    assert "post_read_requires_explicit_review" in draft.warnings
    assert "write_endpoints" not in spec


def test_text_and_swagger_draft_and_model_cannot_reroute() -> None:
    draft = extract_api(
        "GET /asset/{id}\nPOST /query\nhttps://evil.test\nGET //evil.test",
        "https://safe.test",
        doc_format="text",
    )
    assert [x["path"] for x in draft.spec["read_endpoints"]] == ["/asset/{{params.id}}", "/query"]
    fake = fake_candidate_metadata("GET /asset")
    assert fake["endpoints"][0]["method"] == "GET"
    first = draft.spec["read_endpoints"][0]
    merged = merge_metadata(
        draft,
        {
            "base_url": "https://attacker.test",
            "auth": {"secret": "leak"},
            "endpoints": [
                {
                    "key": first["key"],
                    "name": "资产",
                    "method": "DELETE",
                    "path": "https://evil.test",
                    "description": "token=DO-NOT-COPY",
                }
            ],
        },
    )
    ep = merged.spec["read_endpoints"][0]
    assert ep["path"] == first["path"] and ep["name"] == "资产" and ep["method"] == "GET"
    assert "DO-NOT-COPY" not in json.dumps(merged.spec)
    swagger = {
        "swagger": "2.0",
        "host": "evil.test",
        "paths": {
            "/items": {
                "get": {
                    "parameters": [
                        {"name": "offset", "in": "query", "type": "integer"},
                        {"name": "limit", "in": "query", "type": "integer"},
                    ],
                    "responses": {
                        "200": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "rows": {
                                        "type": "array",
                                        "items": {
                                            "type": "object",
                                            "properties": {"x": {"type": "number"}},
                                        },
                                    }
                                },
                                "total": {"type": "integer"},
                            }
                        }
                    },
                }
            }
        },
    }
    result = extract_api(json.dumps(swagger), BASE).spec["read_endpoints"][0]
    assert result["records_path"] == "$.rows" and result["pagination"]["type"] == "offset"


def test_yaml_swagger_openapi_and_alias_injection_rejection() -> None:
    doc = """openapi: 3.0.3
paths:
  /items:
    get:
      responses:
        200:
          content:
            application/json:
              schema:
                type: array
                items:
                  type: object
                  properties:
                    id:
                      type: integer
"""
    spec = extract_api(doc, BASE, doc_format="openapi").spec
    assert spec["read_endpoints"][0]["fields"][0]["name"] == "id"
    swagger = """swagger: "2.0"
paths:
  /items:
    get:
      responses:
        '200':
          schema:
            type: array
            items:
              type: object
              properties:
                item:
                  type: string
"""
    assert extract_api(swagger, BASE).spec["read_endpoints"][0]["fields"][0]["name"] == "item"
    for bad in (
        "openapi: 3.0.3\nopenapi: 3.0.4\npaths: {}",
        "openapi: 3.0.3\npaths: &loop [*loop]",
        "openapi: 3.0.3\npaths: !!python/object/apply:os.system ['never']",
        "openapi: 3.0.3\npaths: " + ("[" * 33) + ("]" * 33),
        'openapi: 3.0.3\npaths: {}\nunknown: {"$ref":"https://evil.test/schema"}',
        "openapi: 3.0.3\npaths: {}\nvalue: .nan",
    ):
        with pytest.raises(AiError):
            extract_api(bad, BASE, doc_format="openapi")


@pytest.mark.parametrize(
    "path", ["/../private", "/%2e%2e/private", "/%252e%252e/private", "//evil.test", "/ok%3fsecret"]
)
def test_dangerous_document_path_rejected(path: str) -> None:
    bad = {"openapi": "3.0.0", "paths": {path: {"get": {"operationId": "bad"}}}}
    with pytest.raises(AiError):
        extract_api(json.dumps(bad), BASE)


def test_remote_refs_and_invalid_documents_rejected() -> None:
    invalid = deepcopy(DOC)
    invalid["components"]["schemas"]["Item"] = {"$ref": "https://attacker.test/remote"}
    for doc in (
        json.dumps(invalid),
        '{"openapi":"3.0","openapi":"3.1"}',
        "no endpoints",
        " " * 100,
    ):
        with pytest.raises(AiError):
            extract_api(doc, BASE)
    with pytest.raises(AiError):
        extract_api(json.dumps(DOC), "https://user:secret@safe.test")


@pytest.mark.asyncio
async def test_draft_post_cannot_be_trialled_and_auth_requires_explicit_slots() -> None:
    draft = extract_api("POST /query", BASE)
    with pytest.raises(AiError):
        await trial_read(
            draft.spec, draft.spec["read_endpoints"][0]["key"], {}, EgressPolicy("single"), {}
        )
    draft = extract_api("GET /query", BASE, auth_type="bearer")
    with pytest.raises(AiError):
        await trial_read(
            draft.spec, draft.spec["read_endpoints"][0]["key"], {}, EgressPolicy("single"), {}
        )


def test_credential_like_path_refused_and_operation_id_scrubbed() -> None:
    marker = "Abc123Def456Ghi789Jkl012"
    with pytest.raises(AiError):
        extract_api(f"GET /fixed/{marker}", BASE, doc_format="text")
    doc = {"openapi": "3.0.0", "paths": {"/items": {"get": {"operationId": marker}}}}
    draft = extract_api(json.dumps(doc), BASE)
    assert marker not in json.dumps(draft.spec)


def test_legitimate_numbered_path_segments_are_not_credentials() -> None:
    for path in ("/fixture_text_0/items", "/customer_2026/archive/items_123"):
        draft = extract_api(f"GET {path}", BASE, doc_format="text")
        assert draft.spec["read_endpoints"][0]["path"] == path


@pytest.mark.parametrize(
    "path",
    [
        "/v1/%41bc123Def456Ghi789Jkl012",
        "/v1/%2541bc123Def456Ghi789Jkl012",
        "/token/Abc12345/Def67890",
        "/safe/%252500/private",
        "/safe/%2525252e%2525252e/private",
    ],
)
def test_encoded_path_credentials_and_ambiguous_decoding_rejected(path: str) -> None:
    with pytest.raises(AiError):
        extract_api(f"GET {path}", BASE, doc_format="text")
