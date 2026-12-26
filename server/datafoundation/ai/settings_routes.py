"""AI settings and recorded usage, no model calls or credential projection."""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt

from datafoundation.ai.fake.provider import FakeProvider
from datafoundation.ai.gateway import _lock
from datafoundation.api.errors import ApiError
from datafoundation.api.routes import API_PREFIX, RouteSpec, current_principal, page_route
from datafoundation.api.settings_routes import _scope
from datafoundation.audit.oplog import Actor, record
from datafoundation.config import Secret, Settings
from datafoundation.logs import redact_text
from datafoundation.store import Database, Tx

Feature = Literal[
    "connect",
    "catalog",
    "metric_draft",
    "ask",
    "dashboard",
    "insight",
    "model_draft",
    "quality_rule",
]
_FEATURES: tuple[Feature, ...] = (
    "connect",
    "catalog",
    "metric_draft",
    "ask",
    "dashboard",
    "insight",
    "model_draft",
    "quality_rule",
)
MAX_SAFE_TOKENS = 2**53 - 1
_READ = RouteSpec(feature="df.settings.manage", mutating=False)
_WRITE = RouteSpec(feature="df.settings.manage", mutating=True)
router = APIRouter(prefix=API_PREFIX, tags=["ai-settings"])


class AiSettingsView(BaseModel):
    provider: str
    model: str | None
    enabled: bool
    features: dict[Feature, bool]
    monthly_token_limit: int
    user_daily_token_limit: int
    samples_to_model: bool


class AiSettingsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    features: dict[Feature, StrictBool] | None = None
    monthly_token_limit: StrictInt | None = None
    user_daily_token_limit: StrictInt | None = None
    samples_to_model: StrictBool | None = None


class MonthUsage(BaseModel):
    used: int
    limit: int
    reserved: int


class UsageTotals(BaseModel):
    input_tokens: int
    output_tokens: int
    used: int
    calls: int


class FeatureUsage(UsageTotals):
    feature: str


class UserUsage(UsageTotals):
    user_id: UUID | None
    name: str | None


class DayUsage(UsageTotals):
    day: date


class AiUsageView(BaseModel):
    month: MonthUsage
    by_feature: list[FeatureUsage]
    by_user: list[UserUsage]
    by_day: list[DayUsage]
    by_user_total: int
    by_user_truncated: bool
    timezone: str


def _json_object(raw: object) -> dict[str, Any]:
    try:
        obj = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        raise ApiError("ai_settings_invalid") from None
    if not isinstance(obj, dict):
        raise ApiError("ai_settings_invalid")
    return obj


def _count(value: object) -> int:
    # PG sum(bigint) is numeric; disallow loss of precision in JS clients rather
    # than silently truncating counters or overstating available quota.
    try:
        if type(value) is bool or not isinstance(value, (int, Decimal)):
            raise ValueError
        if not 0 <= int(value) <= MAX_SAFE_TOKENS or int(value) != value:
            raise ValueError
        return int(value)
    except (TypeError, ValueError, OverflowError):
        raise ApiError("ai_settings_invalid") from None


def _safe_model(settings: Settings) -> str | None:
    if settings.llm_provider == "fake":
        return FakeProvider.model
    value, key = settings.llm_model, settings.llm_api_key
    return (
        value
        if isinstance(value, str)
        and 1 <= len(value) <= 100
        and redact_text(value) == value
        and isinstance(key, Secret)
        and key.reveal() not in value
        else None
    )


def _view(row: dict[str, Any], settings: Settings) -> AiSettingsView:
    flags = _json_object(row["features"])
    if (
        any(key in flags and type(flags[key]) is not bool for key in _FEATURES)
        or type(row["samples_to_model"]) is not bool
    ):
        raise ApiError("ai_settings_invalid")
    return AiSettingsView(
        provider=str(settings.llm_provider),
        model=_safe_model(settings),
        enabled=bool(settings.ai_enabled),
        features={key: flags.get(key) is True for key in _FEATURES},
        monthly_token_limit=_count(row["monthly_token_limit"]),
        user_daily_token_limit=_count(row["user_daily_token_limit"]),
        samples_to_model=row["samples_to_model"],
    )


def _updated(old: dict[str, Any], body: AiSettingsPatch) -> dict[str, Any]:
    result = dict(old)
    issues = []
    for key in sorted(body.model_fields_set):
        value = getattr(body, key)
        if value is None or (
            key in {"monthly_token_limit", "user_daily_token_limit"}
            and not 0 <= value <= MAX_SAFE_TOKENS
        ):
            issues.append({"field": key, "message": "设置值超出允许范围或为空"})
        elif key == "features":
            result[key] = _json_object(old[key]) | value
        else:
            result[key] = value
    if issues:
        raise ApiError("ai_settings_invalid", details=issues)
    return result


async def _row(tx: Tx, tenant: UUID, *, write: bool = False) -> dict[str, Any]:
    row = await tx.fetchrow(
        "SELECT features,monthly_token_limit,user_daily_token_limit,samples_to_model "
        "FROM df.ai_settings WHERE tenant_id=$1 FOR UPDATE"
        if write
        else "SELECT features,monthly_token_limit,user_daily_token_limit,samples_to_model "
        "FROM df.ai_settings WHERE tenant_id=$1",
        tenant,
    )
    if row is None:
        raise ApiError("ai_settings_invalid")
    return dict(row) | {"features": _json_object(row["features"])}


@page_route(router, "GET", "/ai/settings", spec=_READ)
async def get_settings(request: Request) -> AiSettingsView:
    p = current_principal(request)
    db: Database = request.app.state.db
    async with db.in_tenant(p.tenant_id) as tx:
        await _scope(tx, p)
        return _view(await _row(tx, p.tenant_id), request.app.state.settings)


@page_route(router, "PUT", "/ai/settings", spec=_WRITE)
async def put_settings(request: Request, body: AiSettingsPatch) -> AiSettingsView:
    p = current_principal(request)
    db: Database = request.app.state.db
    async with db.in_tenant(p.tenant_id) as tx:
        # Same order as Gateway: AI quota advisory lock before the tenant lock.
        # Existing reservations remain charged; a new admission sees the new
        # limits, and in-flight output is reauthorized against policy_version.
        await _lock(tx, p.tenant_id)
        await _scope(tx, p, write=True)
        old = await _row(tx, p.tenant_id, write=True)
        new = _updated(old, body)
        cfg: Settings = request.app.state.settings
        old_view, new_view = _view(old, cfg), _view(new, cfg)
        if new != old:
            await tx.execute(
                """UPDATE df.ai_settings SET features=$2::jsonb,monthly_token_limit=$3,
                  user_daily_token_limit=$4,samples_to_model=$5,updated_by=$6,updated_at=clock_timestamp()
                  WHERE tenant_id=$1""",
                p.tenant_id,
                json.dumps(new["features"], sort_keys=True),
                new["monthly_token_limit"],
                new["user_daily_token_limit"],
                new["samples_to_model"],
                p.user_id,
            )
            await tx.execute(
                "UPDATE df.tenants SET policy_version=policy_version+1,"
                "updated_at=clock_timestamp() WHERE id=$1",
                p.tenant_id,
            )
            omit = {"provider", "model", "enabled"}
            await record(
                tx,
                tenant_id=p.tenant_id,
                actor=Actor("member", str(p.user_id), p.name),
                action="ai.settings_update",
                target_type="ai_settings",
                target_id=str(p.tenant_id),
                before=old_view.model_dump(exclude=omit),
                after=new_view.model_dump(exclude=omit),
            )
        return new_view


# One DB statement for actual usage, including the reservation charge visible
# to the quota gate. All rows are aggregated in PG; no request/response/prompt
# content is read. Bound user result size and report truncation explicitly.
_USAGE_SQL = """WITH usage_rows AS MATERIALIZED (
 SELECT feature,user_id,(created_at AT TIME ZONE $3::text)::date AS day,
        input_tokens::bigint AS inp,output_tokens::bigint AS out,created_at
   FROM df.ai_usage WHERE created_at>=LEAST($1::timestamptz,$2::timestamptz)
      AND created_at<=$4::timestamptz
), groups AS MATERIALIZED (
 SELECT feature,user_id,day,grouping(feature,user_id,day) AS grouping_key,
        COALESCE(sum(inp),0) AS input_tokens,COALESCE(sum(out),0) AS output_tokens,
        COALESCE(sum(inp+out),0) AS used,count(*) AS calls
   FROM usage_rows WHERE created_at>=$1::timestamptz
  GROUP BY GROUPING SETS ((feature),(user_id),(day))
), top_users AS (
 SELECT g.user_id,m.name,g.input_tokens,g.output_tokens,g.used,g.calls FROM groups g
 LEFT JOIN df.org_members m ON m.id=g.user_id WHERE grouping_key=5
 ORDER BY g.used DESC,g.user_id NULLS LAST LIMIT 1000
)
SELECT (SELECT COALESCE(sum(inp+out),0) FROM usage_rows
         WHERE created_at>=$2::timestamptz) AS month_used,
       (SELECT COALESCE(sum(reserved_tokens),0) FROM df.ai_usage_reservations
         WHERE created_at>=$2::timestamptz AND created_at<=$4::timestamptz) AS reserved,
       (SELECT COALESCE(jsonb_agg(to_jsonb(g) - 'grouping_key' - 'user_id' - 'day'
                                ORDER BY g.feature),'[]'::jsonb)
          FROM groups g WHERE grouping_key=3) AS features,
       (SELECT COALESCE(jsonb_agg(to_jsonb(u) ORDER BY u.used DESC,u.user_id NULLS LAST),
                        '[]'::jsonb)
          FROM top_users u) AS users,
       (SELECT count(*) FROM groups WHERE grouping_key=5) AS users_count,
       (SELECT COALESCE(jsonb_agg(to_jsonb(g) - 'grouping_key' - 'feature' - 'user_id'
                                ORDER BY g.day),'[]'::jsonb)
          FROM groups g WHERE grouping_key=6) AS days"""


def _objects(raw: object) -> list[dict[str, Any]]:
    try:
        values = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        raise ApiError("ai_settings_invalid") from None
    if not isinstance(values, list) or any(not isinstance(v, dict) for v in values):
        raise ApiError("ai_settings_invalid")
    for value in values:
        for key in ("input_tokens", "output_tokens", "used", "calls"):
            value[key] = _count(value.get(key))
        if "name" in value and isinstance(value["name"], str):
            name = value["name"]
            value["name"] = redact_text(name)[:100]
    return values


@page_route(router, "GET", "/ai/usage", spec=_READ)
async def get_usage(request: Request, days: str = Query(default="30")) -> AiUsageView:
    if not re.fullmatch(r"[1-9][0-9]{0,2}", days) or not 1 <= int(days) <= 365:
        raise ApiError("bad_request")
    p = current_principal(request)
    db: Database = request.app.state.db
    now = request.app.state.clock.now()
    async with db.in_tenant(p.tenant_id) as tx:
        await _scope(tx, p)
        timezone = await tx.fetchval("SELECT timezone FROM df.org_snapshots")
        try:
            if not isinstance(timezone, str):
                raise ValueError
            zone = ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ApiError("permission_denied") from None
        today = now.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
        first = today - timedelta(days=int(days) - 1)
        month = today.replace(day=1)
        cfg = _view(await _row(tx, p.tenant_id), request.app.state.settings)
        row = await tx.fetchrow(_USAGE_SQL, first, month, timezone, now)
        if row is None:
            raise ApiError("internal_error")
        users_count = _count(row["users_count"])
        return AiUsageView(
            month=MonthUsage(
                used=_count(row["month_used"]),
                limit=cfg.monthly_token_limit,
                reserved=_count(row["reserved"]),
            ),
            by_feature=[FeatureUsage(**r) for r in _objects(row["features"])],
            by_user=[UserUsage(**r) for r in _objects(row["users"])],
            by_day=[DayUsage(**r) for r in _objects(row["days"])],
            by_user_total=users_count,
            by_user_truncated=users_count > 1000,
            timezone=timezone,
        )
