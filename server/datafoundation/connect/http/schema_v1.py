"""Exact schema from 06 §5.2, not executable tenant code."""

from typing import Any

SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "urn:datafoundation:schema:http-api-spec:1",
    "title": "数据基座 HTTP 接口规格 v1",
    "type": "object",
    "additionalProperties": False,
    "required": ["spec_version", "base_url", "auth"],
    "properties": {
        "spec_version": {"const": 1},
        "base_url": {
            "type": "string",
            "maxLength": 500,
            "pattern": "^https?://[^/?#\\s@]+(/[^?#\\s]*)?$",
        },
        "time_zone": {"type": "string", "maxLength": 64, "default": "UTC"},
        "default_headers": {"$ref": "#/$defs/string_map"},
        "default_query": {"$ref": "#/$defs/string_map"},
        "auth": {"$ref": "#/$defs/auth"},
        "test_endpoint": {"$ref": "#/$defs/key"},
        "error_check": {"$ref": "#/$defs/error_check"},
        "timeouts": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "connect_ms": {
                    "type": "integer",
                    "minimum": 1000,
                    "maximum": 10000,
                    "default": 10000,
                },
                "read_ms": {
                    "type": "integer",
                    "minimum": 1000,
                    "maximum": 120000,
                    "default": 30000,
                },
            },
        },
        "rate_limit": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "requests_per_second": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "maximum": 50,
                    "default": 5,
                },
                "burst": {"type": "integer", "minimum": 1, "maximum": 50, "default": 5},
            },
        },
        "retry": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "max_attempts": {"type": "integer", "minimum": 1, "maximum": 5, "default": 3},
                "backoff_initial_ms": {
                    "type": "integer",
                    "minimum": 200,
                    "maximum": 10000,
                    "default": 1000,
                },
                "backoff_max_ms": {
                    "type": "integer",
                    "minimum": 1000,
                    "maximum": 30000,
                    "default": 30000,
                },
                "retry_on_status": {
                    "type": "array",
                    "items": {"enum": [408, 425, 429, 500, 502, 503, 504]},
                    "default": [429, 502, 503, 504],
                    "uniqueItems": True,
                },
            },
        },
        "response_limits": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "max_bytes": {
                    "type": "integer",
                    "minimum": 1048576,
                    "maximum": 52428800,
                    "default": 10485760,
                }
            },
        },
        "follow_redirects": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "max_hops": {"type": "integer", "minimum": 0, "maximum": 3, "default": 0},
                "allowed_hosts": {
                    "type": "array",
                    "maxItems": 10,
                    "items": {"type": "string", "maxLength": 253},
                },
            },
        },
        "read_endpoints": {
            "type": "array",
            "maxItems": 100,
            "items": {"$ref": "#/$defs/read_endpoint"},
        },
        "write_endpoints": {
            "type": "array",
            "maxItems": 100,
            "items": {"$ref": "#/$defs/write_endpoint"},
        },
    },
    "$defs": {
        "key": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,62}$"},
        "secret_slot": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,63}$"},
        "template": {"type": "string", "maxLength": 1000},
        "string_map": {
            "type": "object",
            "maxProperties": 20,
            "additionalProperties": {"$ref": "#/$defs/template"},
        },
        "json_path": {
            "type": "string",
            "maxLength": 200,
            "pattern": "^\\$((\\.[A-Za-z_][A-Za-z0-9_]*)|(\\['[^'\\]]+'\\])|(\\[[0-9]+\\]))*$",
        },
        "path_template": {"type": "string", "maxLength": 500, "pattern": "^/[^?#\\s]*$"},
        "error_check": {
            "type": "object",
            "additionalProperties": False,
            "required": ["path", "ok_values"],
            "properties": {
                "path": {"$ref": "#/$defs/json_path"},
                "ok_values": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 10,
                    "items": {"type": ["string", "integer", "boolean"]},
                },
                "message_path": {"$ref": "#/$defs/json_path"},
            },
        },
        "auth": {
            "oneOf": [
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["type"],
                    "properties": {"type": {"const": "none"}},
                },
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["type", "in", "name", "secret"],
                    "properties": {
                        "type": {"const": "api_key"},
                        "in": {"enum": ["header", "query"]},
                        "name": {"type": "string", "pattern": "^[A-Za-z0-9_.-]{1,64}$"},
                        "secret": {"$ref": "#/$defs/secret_slot"},
                    },
                },
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["type", "secret"],
                    "properties": {
                        "type": {"const": "bearer"},
                        "secret": {"$ref": "#/$defs/secret_slot"},
                    },
                },
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["type", "username", "secret"],
                    "properties": {
                        "type": {"const": "basic"},
                        "username": {"type": "string", "maxLength": 256},
                        "secret": {"$ref": "#/$defs/secret_slot"},
                    },
                },
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["type", "token_url", "client_id", "secret"],
                    "properties": {
                        "type": {"const": "oauth2_client_credentials"},
                        "token_url": {"type": "string", "maxLength": 500, "pattern": "^https?://"},
                        "client_id": {"type": "string", "maxLength": 256},
                        "secret": {"$ref": "#/$defs/secret_slot"},
                        "scope": {"type": "string", "maxLength": 500},
                        "audience": {"type": "string", "maxLength": 500},
                        "client_auth": {"enum": ["basic", "body"], "default": "body"},
                        "request": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "method": {"enum": ["POST", "GET"], "default": "POST"},
                                "format": {"enum": ["form", "json", "query"], "default": "form"},
                                "client_id_field": {
                                    "type": "string",
                                    "maxLength": 64,
                                    "default": "client_id",
                                },
                                "client_secret_field": {
                                    "type": "string",
                                    "maxLength": 64,
                                    "default": "client_secret",
                                },
                                "grant_type": {
                                    "type": ["string", "null"],
                                    "default": "client_credentials",
                                },
                                "extra_params": {"$ref": "#/$defs/string_map"},
                            },
                        },
                        "response": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "access_token_path": {"$ref": "#/$defs/json_path"},
                                "expires_in_path": {"$ref": "#/$defs/json_path"},
                                "default_ttl_seconds": {
                                    "type": "integer",
                                    "minimum": 60,
                                    "maximum": 86400,
                                    "default": 3600,
                                },
                            },
                        },
                        "inject": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "in": {"enum": ["header", "query"], "default": "header"},
                                "name": {
                                    "type": "string",
                                    "pattern": "^[A-Za-z0-9_.-]{1,64}$",
                                    "default": "Authorization",
                                },
                                "prefix": {"type": "string", "maxLength": 20, "default": "Bearer "},
                            },
                        },
                    },
                },
            ]
        },
        "pagination": {
            "oneOf": [
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["type"],
                    "properties": {"type": {"const": "none"}},
                },
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["type", "offset_param", "limit_param", "limit"],
                    "properties": {
                        "type": {"const": "offset"},
                        "in": {"enum": ["query", "body"], "default": "query"},
                        "offset_param": {"type": "string", "maxLength": 64},
                        "limit_param": {"type": "string", "maxLength": 64},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                        "start": {"type": "integer", "minimum": 0, "default": 0},
                        "total_path": {"$ref": "#/$defs/json_path"},
                    },
                },
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["type", "page_param", "size"],
                    "properties": {
                        "type": {"const": "page"},
                        "in": {"enum": ["query", "body"], "default": "query"},
                        "page_param": {"type": "string", "maxLength": 64},
                        "start": {"enum": [0, 1], "default": 1},
                        "size_param": {"type": "string", "maxLength": 64},
                        "size": {"type": "integer", "minimum": 1, "maximum": 1000},
                        "total_pages_path": {"$ref": "#/$defs/json_path"},
                        "total_path": {"$ref": "#/$defs/json_path"},
                    },
                },
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["type", "cursor_param", "cursor_path"],
                    "properties": {
                        "type": {"const": "cursor"},
                        "in": {"enum": ["query", "body"], "default": "query"},
                        "cursor_param": {"type": "string", "maxLength": 64},
                        "cursor_path": {"$ref": "#/$defs/json_path"},
                    },
                },
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["type", "next_url_path"],
                    "properties": {
                        "type": {"const": "next_url"},
                        "next_url_path": {"$ref": "#/$defs/json_path"},
                    },
                },
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["type"],
                    "properties": {
                        "type": {"const": "link_header"},
                        "rel": {"type": "string", "maxLength": 32, "default": "next"},
                    },
                },
            ]
        },
        "field": {
            "type": "object",
            "additionalProperties": False,
            "required": ["name", "path", "type"],
            "properties": {
                "name": {"$ref": "#/$defs/key"},
                "path": {"$ref": "#/$defs/json_path"},
                "type": {
                    "enum": [
                        "string",
                        "integer",
                        "decimal",
                        "float",
                        "boolean",
                        "date",
                        "timestamp",
                        "timestamptz",
                        "json",
                    ]
                },
                "scale": {"type": "integer", "minimum": 0, "maximum": 18},
                "format": {"type": "string", "maxLength": 64},
                "label": {"type": "string", "maxLength": 50},
            },
        },
        "read_endpoint": {
            "type": "object",
            "additionalProperties": False,
            "required": ["key", "name", "method", "path"],
            "properties": {
                "key": {"$ref": "#/$defs/key"},
                "name": {"type": "string", "minLength": 1, "maxLength": 50},
                "description": {"type": "string", "maxLength": 500},
                "method": {"enum": ["GET", "POST"]},
                "safe": {"type": "boolean", "default": False},
                "path": {"$ref": "#/$defs/path_template"},
                "query": {"$ref": "#/$defs/string_map"},
                "headers": {"$ref": "#/$defs/string_map"},
                "body": {},
                "params": {"type": "object"},
                "pagination": {"$ref": "#/$defs/pagination"},
                "records_path": {"$ref": "#/$defs/json_path"},
                "primary_key": {"type": "array", "maxItems": 5, "items": {"$ref": "#/$defs/key"}},
                "incremental": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["cursor_field", "param", "format"],
                    "properties": {
                        "cursor_field": {"$ref": "#/$defs/key"},
                        "param": {"type": "string", "maxLength": 64},
                        "in": {"enum": ["query", "body"], "default": "query"},
                        "format": {"type": "string", "maxLength": 64},
                        "initial_value": {"type": ["string", "integer"]},
                        "lookback_seconds": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": 604800,
                            "default": 0,
                        },
                    },
                },
                "fields": {"type": "array", "maxItems": 500, "items": {"$ref": "#/$defs/field"}},
                "error_check": {"$ref": "#/$defs/error_check"},
                "max_pages": {"type": "integer", "minimum": 1, "maximum": 100000, "default": 10000},
                "as_dataset": {"type": "boolean", "default": True},
                "realtime": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "enabled": {"type": "boolean", "default": False},
                        "max_rows": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 200,
                            "default": 50,
                        },
                        "max_pages": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1},
                        "timeout_ms": {
                            "type": "integer",
                            "minimum": 1000,
                            "maximum": 10000,
                            "default": 8000,
                        },
                    },
                },
            },
        },
        "write_endpoint": {
            "type": "object",
            "additionalProperties": False,
            "required": ["key", "name", "method", "path"],
            "properties": {
                "key": {"$ref": "#/$defs/key"},
                "name": {"type": "string", "minLength": 1, "maxLength": 50},
                "description": {"type": "string", "maxLength": 500},
                "method": {"enum": ["POST", "PUT", "PATCH", "DELETE"]},
                "path": {"$ref": "#/$defs/path_template"},
                "query": {"$ref": "#/$defs/string_map"},
                "headers": {"$ref": "#/$defs/string_map"},
                "body": {},
                "success": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "status": {
                            "type": "array",
                            "minItems": 1,
                            "items": {"type": "integer", "minimum": 200, "maximum": 299},
                            "default": [200, 201, 202, 204],
                        },
                        "check": {"$ref": "#/$defs/error_check"},
                    },
                },
                "existence_check": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["path"],
                    "properties": {
                        "method": {"const": "GET"},
                        "path": {"$ref": "#/$defs/path_template"},
                        "query": {"$ref": "#/$defs/string_map"},
                        "expect_status": {
                            "type": "array",
                            "items": {"type": "integer"},
                            "default": [200],
                        },
                    },
                },
                "idempotency_header": {
                    "type": ["string", "null"],
                    "pattern": "^[A-Za-z0-9-]{1,64}$",
                    "default": None,
                },
                "timeout_ms": {
                    "type": "integer",
                    "minimum": 1000,
                    "maximum": 30000,
                    "default": 10000,
                },
            },
        },
    },
}
