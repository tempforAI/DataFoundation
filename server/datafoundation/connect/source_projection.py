"""Typed source page DTOs and secret-safe configuration projection."""

from __future__ import annotations

import copy
import json
import re
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StrictBool,
    StrictInt,
    field_validator,
)

from datafoundation.connect.http.spec import SpecFailure, validate_spec
from datafoundation.connect.source import SourceValidationError, parse_database_config
from datafoundation.logs import redact_text
from datafoundation.store import Row

_CREDENTIAL_KEY = re.compile(
    r"password|passwd|pwd|secret|token|authorization|cookie|api[_-]?key|private[_-]?key|client[_-]?secret",
    re.I,
)
_ENTROPY = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9_+/=-]{24,}(?![A-Za-z0-9])")
_TEMPLATE = re.compile(r"\{\{(?:params\.[a-z][a-z0-9_]{0,62}|incremental\.value)\}\}")


class SourceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=2, max_length=32)
    name: str = Field(min_length=1, max_length=50)
    type: str
    description: str = Field(default="", max_length=500)
    config: dict[str, Any]
    credentials: dict[str, SecretStr] = Field(default_factory=dict, max_length=8)
    allow_actions: StrictBool = False
    max_concurrency: StrictInt | None = Field(default=None, ge=1, le=16)
    query_timeout_seconds: StrictInt = Field(default=30, ge=1, le=300)
    owner_id: UUID | None = None
    network: dict[str, Any] | None = None


class DraftTest(SourceIn):
    params: dict[str, Any] = Field(default_factory=dict)


class SavedTest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    params: dict[str, Any] = Field(default_factory=dict)


class SourcePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    config_version: StrictInt = Field(ge=1)
    if_updated_at: AwareDatetime | None = None
    name: str | None = Field(default=None, min_length=1, max_length=50)
    description: str | None = Field(default=None, max_length=500)
    config: dict[str, Any] | None = None
    credentials: dict[str, SecretStr] | None = Field(default=None, max_length=8)
    allow_actions: StrictBool | None = None
    max_concurrency: StrictInt | None = Field(default=None, ge=1, le=16)
    query_timeout_seconds: StrictInt | None = Field(default=None, ge=1, le=300)

    @field_validator("if_updated_at", mode="before")
    @classmethod
    def _timestamp(cls, value: object) -> object:
        if isinstance(value, datetime):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("timezone required")
            return value
        if not isinstance(value, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})",
            value,
        ):
            raise ValueError("RFC3339 timestamp required")
        return value


class ImpactConfirm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    impact_digest: str = Field(pattern=r"^[0-9a-f]{16}$")


class DeleteConfirm(ImpactConfirm):
    cascade_datasets: Literal[True]
    delete_data: StrictBool = False


class ImpactItem(BaseModel):
    kind: str
    id: UUID | None
    name: str | None
    effect: str
    depth: int = 1


class ImpactOut(BaseModel):
    impact_digest: str
    items: list[ImpactItem]
    total: int
    truncated: bool = False
    blocked: bool


class CredentialOut(BaseModel):
    set: bool
    updated_at: datetime | None = None
    updated_by: UUID | None = None


class Connectivity(BaseModel):
    status: Literal["unknown", "ok", "failed"]
    category: str
    checked_at: datetime | None
    config_version_tested: int | None
    needs_retest: bool


class Discovery(BaseModel):
    status: Literal["never", "running", "succeeded", "failed", "stale"]
    discovered_at: datetime | None
    last_seq: int | None
    truncated: bool


class Member(BaseModel):
    id: UUID
    name: str


class SourceOut(BaseModel):
    id: UUID
    key: str
    name: str
    type: str
    description: str
    config: dict[str, Any]
    config_redacted: bool = False
    my_actions: list[Literal["discover", "manage"]] = Field(default_factory=list)
    credentials: dict[str, CredentialOut]
    allow_actions: bool
    max_concurrency: int
    query_timeout_seconds: int
    lifecycle: Literal["draft", "enabled", "disabled"]
    connectivity: Connectivity
    discovery: Discovery
    config_version: int
    owner: Member
    created_at: datetime
    updated_at: datetime
    # No imaginary runtime circuit breaker for unsupported implementations.
    circuit: dict[str, Any] | None = None
    network: dict[str, Any]


class SourcesOut(BaseModel):
    items: list[SourceOut]
    total: int


class LifecycleCounts(BaseModel):
    draft: int
    enabled: int
    disabled: int


class SummaryOut(BaseModel):
    total: int
    by_lifecycle: LifecycleCounts
    connectivity_failed: int
    discovery_stale: int


class TestOut(BaseModel):
    ok: bool
    category: str
    message: str
    warnings: list[str]
    server_version: str
    latency_ms: int
    checked_at: datetime


def _literal_secret(key: str, value: Any) -> bool:
    if _CREDENTIAL_KEY.search(key):
        return True
    if not isinstance(value, str) or _TEMPLATE.fullmatch(value):
        return False
    return (
        redact_text(value) != value
        or bool(re.search(r"(?i)(?:password|token|secret|authorization)\s*[:=]\s*\S+", value))
        or any(
            any(c.isalpha() for c in m[0]) and any(c.isdigit() for c in m[0])
            for m in _ENTROPY.finditer(value)
        )
    )


def _sanitize_http(config: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Never disclose literal credentials accidentally entered into a spec.

    Authentication secret *slot names* and parameter template identifiers
    remain declarative; actual supplied secret values are stored separately.
    """
    changed = False

    def values(obj: Any, key: str = "") -> Any:
        nonlocal changed
        if isinstance(obj, dict):
            result = {}
            for k, v in obj.items():
                if _literal_secret(str(k), v):
                    changed = True
                    continue
                result[k] = values(v, str(k))
            return result
        if isinstance(obj, list):
            return [values(v, key) for v in obj]
        if _literal_secret(key, obj):
            changed = True
            return None
        return obj

    result = copy.deepcopy(config)
    for key in ("default_headers", "default_query"):
        if key in result:
            result[key] = values(result[key])
    for group in ("read_endpoints", "write_endpoints"):
        for ep in result.get(group, []):
            for key in ("headers", "query", "body", "existence_check"):
                if key in ep:
                    ep[key] = values(ep[key])
    auth = result.get("auth", {})
    if isinstance(auth, dict):
        if isinstance(auth.get("request"), dict) and "extra_params" in auth["request"]:
            auth["request"]["extra_params"] = values(auth["request"]["extra_params"])
        # A slot identifier may be returned; raw private URLs or embedded
        # credentials may not. Validated P112 URLs reject userinfo.
        for key in ("token_url", "username", "client_id", "scope", "audience"):
            if isinstance(auth.get(key), str) and redact_text(auth[key]) != auth[key]:
                changed = True
                del auth[key]
    return result, changed


def _slots(kind: str, config: dict[str, Any]) -> tuple[str, ...]:
    if kind == "postgresql" or kind in ("mysql", "sqlserver"):
        return ("password",)
    if kind == "http_api":
        auth = config.get("auth", {})
        slot = auth.get("secret") if isinstance(auth, dict) and auth.get("type") != "none" else None
        return (
            (slot,) if isinstance(slot, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,62}", slot) else ()
        )
    return ()


def _source(row: Row, *, can_discover: bool = False, can_manage: bool = False) -> SourceOut:
    config = json.loads(row["config"])
    slots = _slots(row["type"], config)
    redacted = False
    if row["type"] == "http_api":
        try:
            validate_spec(config)
            config, redacted = _sanitize_http(config)
        except (SpecFailure, TypeError, ValueError):
            config, redacted = {}, True
    elif row["type"] in ("postgresql", "mysql", "sqlserver"):
        # Legacy malformed stored config is never blindly returned.
        try:
            config = parse_database_config(row["type"], "single", config).model_dump(mode="json")
        except SourceValidationError:
            config, redacted = {}, True
    elif row["type"] == "file" and config:
        config, redacted = {}, True
    actor = None
    if row["credential_actor"]:
        try:
            actor = UUID(row["credential_actor"])
        except ValueError:
            pass
    cred = {
        slot: CredentialOut(
            set=row["credential_updated_at"] is not None,
            updated_at=row["credential_updated_at"],
            updated_by=actor if row["credential_updated_at"] else None,
        )
        for slot in slots
    }
    return SourceOut(
        **{
            key: row[key]
            for key in (
                "id",
                "key",
                "name",
                "type",
                "description",
                "allow_actions",
                "max_concurrency",
                "query_timeout_seconds",
                "lifecycle",
                "config_version",
                "created_at",
                "updated_at",
            )
        },
        config=config,
        my_actions=(["discover", "manage"] if can_manage else ["discover"] if can_discover else []),
        config_redacted=redacted,
        credentials=cred,
        connectivity=Connectivity(
            status=row["connectivity_status"],
            category=row["connectivity_category"],
            checked_at=row["connectivity_checked_at"],
            config_version_tested=row["connectivity_config_version"],
            needs_retest=row["connectivity_config_version"] != row["config_version"],
        ),
        discovery=Discovery(
            status=row["discovery_status"],
            discovered_at=row["discovered_at"],
            last_seq=row["last_seq"],
            truncated=row["last_truncated"] or False,
        ),
        owner=Member(id=row["owner_id"], name=row["owner_name"] or ""),
        network={"mode": "direct"},
    )
