"""Tenant settings and safe connection facts. Only enforced limit overrides are writable."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from datafoundation.api.errors import ApiError
from datafoundation.api.routes import API_PREFIX, RouteSpec, current_principal, page_route
from datafoundation.audit.oplog import Actor, record
from datafoundation.bridge.manifest import SCOPES
from datafoundation.gateway.exports.files import MAX_BYTES, MAX_ROWS
from datafoundation.gateway.exports.jobs import _bounds
from datafoundation.gateway.exports.xlsx import _RESERVED
from datafoundation.gateway.rewrite import GatewayError
from datafoundation.gateway.service import _LIMITS, QueryLimits, _normalized_limits
from datafoundation.policy.route_context import _db, _now
from datafoundation.store import Tx
from datafoundation.tenancy.principal import Principal

router = APIRouter(prefix=API_PREFIX)
_READ = RouteSpec(feature="df.settings.manage", mutating=False)
_WRITE = RouteSpec(feature="df.settings.manage", mutating=True)
Channel = Literal["web", "sql", "export", "agent", "dashboard"]
Editable = Literal["web", "sql", "export"]
_EDITABLE: tuple[Editable, ...] = ("web", "sql", "export")
Positive = Annotated[StrictInt, Field(ge=1)]


class Limit(BaseModel):
    timeout_seconds: int
    max_rows: int
    max_bytes: int


class Override(BaseModel):
    model_config = ConfigDict(extra="forbid")
    timeout_seconds: Positive | None = None
    max_rows: Positive | None = None
    max_bytes: Positive | None = None


class EditableOverrides(BaseModel):
    model_config = ConfigDict(extra="forbid")
    web: Override | None = None
    sql: Override | None = None
    export: Override | None = None


class LimitInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant: EditableOverrides


class LimitsView(BaseModel):
    platform: dict[Channel, Limit]
    tenant: dict[Channel, Override | None]
    minimum: dict[Editable, Limit]
    editable_channels: list[Editable]
    read_only_reasons: dict[str, str]
    unsupported_existing: bool
    access_log_retention_days: int


class UsageView(BaseModel):
    lake_enabled: bool
    lake_bytes_used: int | None
    lake_quota_bytes: int | None
    lake_table_count: int | None
    lake_table_limit: int | None
    file_bytes_used: int | None
    file_quota_bytes: int | None
    usage_updated_at: datetime | None
    file_usage_source: Literal["tenant_metadata"] = "tenant_metadata"


class Pairing(BaseModel):
    state: str
    protocol_version: str | None
    zens_host: str | None
    paired_at: datetime | None
    last_error_code: str | None


class OrgSnapshot(BaseModel):
    authz_version: int | None
    synced_at: datetime | None
    stale_seconds: int | None
    member_count: int | None


class Installation(BaseModel):
    status: str | None
    scopes: list[str]
    missing_scopes: list[str]


class RecentFailure(BaseModel):
    category: Literal["pairing", "org_snapshot"]
    at: datetime


class ConnectionView(BaseModel):
    pairing: Pairing
    timezone: str | None
    org_snapshot: OrgSnapshot
    installation: Installation
    recent_failures: list[RecentFailure]
    egress_exception_exists: bool
    https: bool


# QueryService clips web preview to 20 after normalization. Agent SQL is
# bounded, but API_FETCH does not read the tenant overrides; dashboard isn't
# mounted. No concurrency setting is accepted or represented as editable.
def _platform() -> dict[Channel, Limit]:
    return {
        "web": Limit(
            max_rows=min(_LIMITS["web"][0], 20),
            timeout_seconds=_LIMITS["web"][1],
            max_bytes=_LIMITS["web"][2],
        ),
        "sql": Limit(
            max_rows=_LIMITS["sql"][0],
            timeout_seconds=_LIMITS["sql"][1],
            max_bytes=_LIMITS["sql"][2],
        ),
        "export": Limit(max_rows=MAX_ROWS, timeout_seconds=300, max_bytes=MAX_BYTES),
        "agent": Limit(
            max_rows=_LIMITS["agent"][0],
            timeout_seconds=_LIMITS["agent"][1],
            max_bytes=_LIMITS["agent"][2],
        ),
        "dashboard": Limit(
            max_rows=_LIMITS["dashboard"][0],
            timeout_seconds=_LIMITS["dashboard"][1],
            max_bytes=_LIMITS["dashboard"][2],
        ),
    }


def _minimum() -> dict[Editable, Limit]:
    return {
        "web": Limit(max_rows=1, timeout_seconds=1, max_bytes=2),
        "sql": Limit(max_rows=1, timeout_seconds=1, max_bytes=2),
        "export": Limit(max_rows=1, timeout_seconds=1, max_bytes=_RESERVED + 1),
    }


def _raw(value: object) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise ApiError("internal_error") from None
    if not isinstance(value, dict):
        raise ApiError("internal_error")
    return value


def _view(raw: dict[str, Any], retention_days: int) -> LimitsView:
    platform = _platform()
    tenant: dict[Channel, Override | None] = {}
    warning = any(key not in platform for key in raw)
    for key, bound in platform.items():
        actual = raw.get(key)
        if actual is None:
            tenant[key] = None
            continue
        if not isinstance(actual, dict):
            tenant[key] = None
            warning = True
            continue
        clean = {
            name: value
            for name, value in actual.items()
            if name in Override.model_fields and type(value) is int and value >= 1
        }
        # Only the known effective numeric fields are returned. Preserve stored
        # historical unsupported channel data, without passing it off as editable.
        warning = warning or key not in _EDITABLE or len(clean) != len(actual)
        for name, val in list(clean.items()):
            cap = getattr(bound, name)
            if key in _EDITABLE and val < (
                2
                if name == "max_bytes" and key != "export"
                else _RESERVED + 1
                if name == "max_bytes"
                else 1
            ):
                warning = True
                clean.pop(name)
                continue
            if val > cap:
                warning = True
                if key == "web" and name == "max_rows" and val <= _LIMITS["web"][0]:
                    clean[name] = cap
                else:
                    clean.pop(name)
        tenant[key] = Override(**clean) if clean else None
    return LimitsView(
        platform=platform,
        tenant=tenant,
        minimum=_minimum(),
        editable_channels=["web", "sql", "export"],
        read_only_reasons={
            "agent": "SQL 的限制已执行，API 工具未统一；暂不可设置整个渠道。",
            "dashboard": "面板渠道未装配。",
            "concurrency_per_member": "未实现租户动态并发覆盖，不接受配置。",
        },
        unsupported_existing=warning,
        access_log_retention_days=retention_days,
    )


def _updated(old: dict[str, Any], body: LimitInput) -> dict[str, Any]:
    updated = {key: value for key, value in old.items() if key not in _EDITABLE}
    platform = _platform()
    minimum = _minimum()
    for channel in _EDITABLE:
        override = getattr(body.tenant, channel)
        if override is None:
            continue
        values = override.model_dump(exclude_none=True)
        for name, value in values.items():
            if not getattr(minimum[channel], name) <= value <= getattr(platform[channel], name):
                raise ApiError("validation_failed", details={"field": f"tenant.{channel}.{name}"})
        if values:
            updated[channel] = values
    # Reuse the actual currently executed validators, not a parallel fictional
    # set of limits. Agent/dashboard remain untouched legacy values only.
    try:
        for channel in ("web", "sql"):
            _normalized_limits(channel, QueryLimits(), updated)
        _bounds(json.dumps(updated))
    except GatewayError:
        raise ApiError("validation_failed") from None
    return updated


async def _scope(tx: Tx, p: Principal, *, write: bool = False) -> None:
    if not p.has("df.settings.manage"):
        raise ApiError("permission_denied")
    locked = await tx.fetchval(
        "SELECT id FROM df.tenants WHERE id=$1 AND status='active' FOR UPDATE"
        if write
        else "SELECT id FROM df.tenants WHERE id=$1 AND status='active' FOR SHARE",
        p.tenant_id,
    )
    if locked != p.tenant_id:
        raise ApiError("tenant_suspended")
    await tx.fetchval(
        "SELECT id FROM df.web_sessions WHERE tenant_id=$1 AND id=$2 FOR SHARE",
        p.tenant_id,
        p.session_id,
    )
    active = await tx.fetchval(
        """SELECT EXISTS(SELECT 1 FROM df.org_members m JOIN df.web_sessions s
       ON s.tenant_id=m.tenant_id AND s.user_id=m.id WHERE m.tenant_id=$1 AND m.id=$2
       AND s.id=$3 AND m.status='active' AND s.ended_at IS NULL
       AND s.idle_expires_at>clock_timestamp() AND s.absolute_expires_at>clock_timestamp()
       AND (m.identity='owner' OR EXISTS(SELECT 1 FROM df.feature_grants f WHERE f.tenant_id=$1
          AND 'df.settings.manage'=ANY(f.features) AND (f.role_key=m.identity OR f.role_key IN
          (SELECT role_key FROM df.org_member_roles WHERE user_id=m.id)))))""",
        p.tenant_id,
        p.user_id,
        p.session_id,
    )
    if active is not True:
        raise ApiError("permission_denied")


def _audit_values(view: LimitsView) -> dict[str, object]:
    result: dict[str, object] = {}
    for channel in _EDITABLE:
        value = view.tenant[channel]
        result[channel] = value.model_dump(exclude_none=True) if value is not None else None
    return result


@page_route(router, "GET", "/settings/limits", spec=_READ)
async def get_limits(request: Request) -> LimitsView:
    p = current_principal(request)
    async with _db(request).in_tenant(p.tenant_id) as tx:
        await _scope(tx, p)
        raw = await tx.fetchval(
            "SELECT query_limits::text FROM df.tenant_settings WHERE tenant_id=$1", p.tenant_id
        )
    return _view(_raw(raw), int(request.app.state.settings.access_log_retention_days))


@page_route(router, "PUT", "/settings/limits", spec=_WRITE)
async def put_limits(request: Request, body: LimitInput) -> LimitsView:
    p = current_principal(request)
    async with _db(request).in_tenant(p.tenant_id) as tx:
        await _scope(tx, p, write=True)
        raw = await tx.fetchval(
            "SELECT query_limits::text FROM df.tenant_settings WHERE tenant_id=$1 FOR UPDATE",
            p.tenant_id,
        )
        old = _raw(raw)
        updated = _updated(old, body)
        if updated != old:
            await tx.execute(
                "UPDATE df.tenant_settings SET query_limits=$2::jsonb,updated_by=$3, "
                "updated_at=clock_timestamp() WHERE tenant_id=$1",
                p.tenant_id,
                json.dumps(updated),
                p.user_id,
            )
            await tx.execute(
                "UPDATE df.tenants SET policy_version=policy_version+1, "
                "updated_at=clock_timestamp() WHERE id=$1",
                p.tenant_id,
            )
            # Audit only verified writable numeric overrides, not arbitrary
            # legacy JSON that may contain unknown sensitive values.
            retention = int(request.app.state.settings.access_log_retention_days)
            before = _audit_values(_view(old, retention))
            after = _audit_values(_view(updated, retention))
            await record(
                tx,
                tenant_id=p.tenant_id,
                action="settings.limits.update",
                actor=Actor("member", str(p.user_id), p.name),
                target_type="tenant",
                target_id=str(p.tenant_id),
                before=before,
                after=after,
                request_id=UUID(request.state.request_id),
            )
    return _view(updated, int(request.app.state.settings.access_log_retention_days))


@page_route(router, "GET", "/settings/usage", spec=_READ)
async def usage(request: Request) -> UsageView:
    p = current_principal(request)
    async with _db(request).in_tenant(p.tenant_id) as tx:
        await _scope(tx, p)
        row = await tx.fetchrow(
            """SELECT file_bytes_used,file_quota_bytes,usage_updated_at
          FROM df.tenants WHERE id=$1""",
            p.tenant_id,
        )
    if row is None:
        raise ApiError("not_found")
    # No mounted DuckLake tenant usage implementation in this phase. Never
    # interpret initial metadata zeros as measured lake use.
    return UsageView(
        lake_enabled=False,
        lake_bytes_used=None,
        lake_quota_bytes=None,
        lake_table_count=None,
        lake_table_limit=None,
        file_bytes_used=row["file_bytes_used"],
        file_quota_bytes=row["file_quota_bytes"],
        usage_updated_at=row["usage_updated_at"],
    )


_ERROR_CODES = frozenset(
    {
        "callback_unreachable",
        "extension_disabled",
        "invalid_client",
        "protocol_incompatible",
        "incompatible_protocol",
        "zens_unavailable",
        "origin_changed",
        "invalid_credentials",
        "invalid_response",
        "remote_failure",
        "tls_failure",
        "scope_missing",
        "invalid_manifest_result",
        "rate_limited",
        "invalid_endpoint",
        "invalid_request",
    }
)
_SCOPE_NAMES = frozenset(SCOPES) | {"notify.send"}


def _hostname(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    try:
        origin = urlsplit(raw)
        if origin.scheme not in ("http", "https") or not origin.hostname:
            return None
        return origin.hostname
    except ValueError:
        return None


def _timezone(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return ZoneInfo(value).key
    except (ValueError, ZoneInfoNotFoundError):
        return None


def _failure_code(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return value if value in _ERROR_CODES else "recorded_failure"


@page_route(router, "GET", "/system/connection", spec=_READ)
async def connection(request: Request) -> ConnectionView:
    p = current_principal(request)
    db = _db(request)
    async with db.in_tenant(p.tenant_id) as tx:
        await _scope(tx, p)
        snapshot = await tx.fetchrow(
            """SELECT o.authz_version,o.timezone,o.synced_at,o.member_count,
         o.last_attempt_at,o.last_error_code,t.org_synced_at FROM df.org_snapshots o
         JOIN df.tenants t ON t.id=o.tenant_id WHERE o.tenant_id=$1""",
            p.tenant_id,
        )
        installation = await tx.fetchrow(
            "SELECT status,scopes FROM df.zens_installations WHERE tenant_id=$1", p.tenant_id
        )
        exception = await tx.fetchval(
            """SELECT EXISTS(SELECT 1 FROM df.tenant_egress_rules
          WHERE tenant_id=$1 AND kind='allow'
          AND (expires_at IS NULL OR expires_at>clock_timestamp()))""",
            p.tenant_id,
        )
    async with db.platform() as tx:
        pairing = await tx.fetchrow("""SELECT state,protocol_version,zens_url,paired_at,
          last_attempt_at,
          last_error_code,scopes_requested FROM df.zens_link WHERE id=1""")
    actual_pair = Pairing(
        state=pairing["state"] if pairing else "unpaired",
        protocol_version=pairing["protocol_version"] if pairing else None,
        zens_host=_hostname(pairing["zens_url"]) if pairing else None,
        paired_at=pairing["paired_at"] if pairing else None,
        last_error_code=_failure_code(pairing["last_error_code"]) if pairing else None,
    )
    approved = sorted(set(installation["scopes"]) & _SCOPE_NAMES) if installation else []
    requested = set(pairing["scopes_requested"]) & _SCOPE_NAMES if pairing else set()
    missing = sorted(requested - set(approved)) if pairing and installation else []
    synced = (
        min(snapshot["synced_at"], snapshot["org_synced_at"])
        if snapshot and snapshot["org_synced_at"] is not None
        else None
    )
    failures = []
    if pairing and actual_pair.last_error_code and pairing["last_attempt_at"] is not None:
        failures.append(RecentFailure(category="pairing", at=pairing["last_attempt_at"]))
    if (
        snapshot
        and _failure_code(snapshot["last_error_code"])
        and snapshot["last_attempt_at"] is not None
    ):
        failures.append(RecentFailure(category="org_snapshot", at=snapshot["last_attempt_at"]))
    return ConnectionView(
        pairing=actual_pair,
        timezone=_timezone(snapshot["timezone"]) if snapshot else None,
        org_snapshot=OrgSnapshot(
            authz_version=snapshot["authz_version"] if snapshot else None,
            synced_at=synced,
            stale_seconds=max(0, int((_now(request) - synced).total_seconds())) if synced else None,
            member_count=snapshot["member_count"] if snapshot else None,
        ),
        installation=Installation(
            status=installation["status"] if installation else None,
            scopes=approved,
            missing_scopes=missing,
        ),
        recent_failures=sorted(failures, key=lambda f: f.at, reverse=True),
        egress_exception_exists=bool(exception),
        https=urlsplit(str(request.app.state.settings.public_url)).scheme == "https",
    )
