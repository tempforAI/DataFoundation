"""`GET /api/v1/me` 骨架(12 §2.1 `Me`;13 §2.8)。

P1-03 给出形状与已有数据能算出的字段;续期空闲时限、CSRF Cookie 补发归统一登录(P1-06),
`ai.degraded` 归智能能力(10 §2),`notices` 里的 `org_snapshot_stale` 归组织快照同步(P1-06)。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import BaseModel

import datafoundation
from datafoundation.api.routes import LOGIN, current_principal, page_route
from datafoundation.bridge.links import zens_web_url
from datafoundation.config import Settings
from datafoundation.store import Database
from datafoundation.tenancy.principal import Principal

IDLE_TIMEOUT_SECONDS = 1800  # 15 DV-13:空闲 30 分钟
WORKER_ALIVE = timedelta(seconds=90)  # 14 §8.1:心跳 90 秒内更新过算在线
# 07 §24 平台限额;租户只能调低(tenant_settings.query_limits)。
PLATFORM_LIMITS: dict[str, dict[str, int]] = {
    "web": {"timeout_seconds": 30, "max_rows": 10_000},
    "sql": {"timeout_seconds": 30, "max_rows": 10_000},
    "export": {"timeout_seconds": 300, "max_rows": 1_000_000},
}


class MeDepartment(BaseModel):
    id: UUID
    name: str


class MeUser(BaseModel):
    id: UUID
    name: str
    email: str
    identity: Literal["owner", "admin", "member"]
    department: MeDepartment | None = None


class MeTenant(BaseModel):
    id: UUID
    name: str


class MeDeployment(BaseModel):
    mode: Literal["single", "saas"]
    tier: int
    worker: bool
    phase_features: list[str]
    lake_enabled: bool
    push_enabled: bool
    proxy_enabled: bool


class MeAiDegraded(BaseModel):
    reason: str


class MeAi(BaseModel):
    enabled: bool
    provider: str
    model: str | None = None
    degraded: MeAiDegraded | None = None


class MeLimit(BaseModel):
    timeout_seconds: int
    max_rows: int


class MeLimits(BaseModel):
    web: MeLimit
    sql: MeLimit
    export: MeLimit


class MeZens(BaseModel):
    web_url: str


class MeSession(BaseModel):
    idle_timeout_seconds: int
    expires_at: datetime


class MeVersions(BaseModel):
    app: str


class MeNotice(BaseModel):
    code: str
    level: Literal["info", "warning"]


class Me(BaseModel):
    user: MeUser
    tenant: MeTenant
    features: list[str]
    deployment: MeDeployment
    ai: MeAi
    timezone: str
    week_start: Literal["monday", "sunday"]
    limits: MeLimits
    zens: MeZens
    session: MeSession
    versions: MeVersions
    notices: list[MeNotice]


router = APIRouter(prefix="/api/v1", tags=["me"])


def _limits(tenant_limits: dict[str, Any]) -> MeLimits:
    merged: dict[str, MeLimit] = {}
    for channel, base in PLATFORM_LIMITS.items():
        lowered = tenant_limits.get(channel) or {}
        merged[channel] = MeLimit(
            timeout_seconds=min(
                base["timeout_seconds"],
                int(lowered.get("timeout_seconds") or base["timeout_seconds"]),
            ),
            max_rows=min(base["max_rows"], int(lowered.get("max_rows") or base["max_rows"])),
        )
    return MeLimits(**merged)


async def _tenant_facts(db: Database, principal: Principal, now: datetime) -> dict[str, Any]:
    async with db.in_tenant(principal.tenant_id) as tx:
        row = await tx.fetchrow(
            """SELECT t.lake_enabled,
                      (SELECT o.timezone FROM df.org_snapshots AS o) AS timezone,
                      (SELECT s.query_limits FROM df.tenant_settings AS s) AS query_limits
                 FROM df.tenants AS t WHERE t.id = $1""",
            principal.tenant_id,
        )
    async with db.platform() as tx:
        worker = await tx.fetchval(
            """SELECT EXISTS (SELECT 1 FROM df.df_worker_heartbeats
                               WHERE role = 'worker' AND beat_at > $1)""",
            now - WORKER_ALIVE,
        )
    facts = dict(row) if row else {}
    facts["worker"] = bool(worker)
    return facts


@page_route(router, "GET", "/me", spec=LOGIN, response_model=Me)
async def get_me(request: Request) -> Me:
    principal = current_principal(request)
    settings: Settings = request.app.state.settings
    facts = await _tenant_facts(request.app.state.db, principal, request.app.state.clock.now())
    raw_limits = facts.get("query_limits") or "{}"
    tenant_limits = json.loads(raw_limits) if isinstance(raw_limits, str) else dict(raw_limits)
    notices = [MeNotice(code=w, level="warning") for w in settings.warnings if w == "http_not_tls"]
    if settings.llm_provider == "fake":
        notices.append(MeNotice(code="ai_fake_provider", level="info"))
    department = (
        MeDepartment(id=principal.department.id, name=principal.department.name)
        if principal.department
        else None
    )
    return Me(
        user=MeUser(
            id=principal.user_id,
            name=principal.name,
            email=principal.email,
            identity=principal.identity,  # type: ignore[arg-type]
            department=department,
        ),
        tenant=MeTenant(id=principal.tenant_id, name=principal.tenant_name),
        features=sorted(principal.features),
        deployment=MeDeployment(
            mode=settings.deploy_mode,  # type: ignore[arg-type]
            tier=settings.tier,
            worker=bool(facts.get("worker")),
            phase_features=[],  # 期一没有 pipeline/semantic/ask/data_api 分组(12 §1 分期表)
            lake_enabled=bool(facts.get("lake_enabled")),
            push_enabled=False,
            proxy_enabled=False,
        ),
        ai=MeAi(
            enabled=bool(settings.ai_enabled),
            provider=str(settings.llm_provider),
            model=settings.llm_model or None,
        ),
        timezone=str(facts.get("timezone") or "UTC"),
        week_start="monday",
        limits=_limits(tenant_limits),
        zens=MeZens(web_url=zens_web_url(settings)),
        session=MeSession(
            idle_timeout_seconds=IDLE_TIMEOUT_SECONDS, expires_at=principal.session_expires_at
        ),
        versions=MeVersions(app=datafoundation.__version__),
        notices=notices,
    )
