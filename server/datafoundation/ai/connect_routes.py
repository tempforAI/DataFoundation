"""P1-16 draft-only HTTP intake; all outbound trial calls are explicit read probes."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from datafoundation.api.error_codes import ERROR_STATUS
from datafoundation.api.errors import ApiError
from datafoundation.api.routes import LOGIN, RouteSpec, current_principal, page_route
from datafoundation.audit.oplog import Actor, record
from datafoundation.config import Secret
from datafoundation.connect.file_http_source import FileHttpSources
from datafoundation.connect.http.spec import SpecFailure
from datafoundation.connect.repository import SourceConflict
from datafoundation.connect.service import _active, _feature
from datafoundation.store import Database, Row
from datafoundation.tenancy.principal import Principal

from .authorized_context import api_document_prompt
from .connect_api import API_METADATA_SCHEMA, extract_api, merge_metadata, trial_reads
from .context import DataBlock, assemble
from .errors import AiError
from .gateway import Caller, Gateway

router = APIRouter(prefix="/api/v1")
_WRITE = RouteSpec(feature="df.source.manage", mutating=True)
_FALLBACK = {
    "ai_disabled",
    "ai_quota_exceeded",
    "llm_error",
    "llm_output_truncated",
    "llm_refused",
    "ai_output_invalid",
}


class DraftBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document: str = Field(min_length=1, max_length=2 * 1024 * 1024)
    base_url: str = Field(max_length=500)
    doc_format: Literal["auto", "openapi", "text"] = "auto"
    auth_type: Literal[
        "auto",
        "none",
        "bearer",
        "basic",
        "api_key_header",
        "api_key_query",
        "oauth2_client_credentials",
    ] = "auto"
    auth_name: str | None = Field(default=None, max_length=64)
    username: str = Field(default="", max_length=256)
    token_url: str | None = Field(default=None, max_length=500)
    client_id: str = Field(default="", max_length=256)
    hint: str = Field(default="", max_length=200)


class Degraded(BaseModel):
    reason: str


class AiMeta(BaseModel):
    provider: str
    model: str
    degraded: Degraded | None = None


class DraftOut(BaseModel):
    id: UUID
    kind: str
    status: str
    content: dict[str, Any] | None
    checks: dict[str, Any]
    created_at: datetime
    expires_at: datetime
    ai: AiMeta


class TrialBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    spec: dict[str, Any]
    endpoints: list[str] = Field(min_length=1, max_length=5)
    credentials: dict[str, SecretStr] = Field(default_factory=dict, max_length=8)
    params: dict[str, dict[str, Any]] = Field(default_factory=dict, max_length=5)


class TrialError(BaseModel):
    code: str


class TrialOut(BaseModel):
    endpoint: str
    ok: bool
    sample_fields: list[dict[str, str]]
    error: TrialError | None = None


class TrialResponse(BaseModel):
    results: list[TrialOut]
    ai: AiMeta


def _view(row: Row) -> DraftOut:
    return DraftOut(
        id=row["id"],
        kind=row["kind"],
        status=row["status"],
        content=json.loads(row["content"]) if isinstance(row["content"], str) else row["content"],
        checks=json.loads(row["checks"]) if isinstance(row["checks"], str) else row["checks"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        ai=AiMeta(
            provider=row["provider"],
            model=row["model"],
            degraded=Degraded(reason=row["degraded_reason"]) if row["degraded_reason"] else None,
        ),
    )


async def _authorize(db: Database, principal: Principal) -> None:
    async with db.in_tenant(principal.tenant_id) as tx:
        await _active(tx, principal)
        await _feature(tx, principal)


def _error(exc: AiError | SourceConflict | SpecFailure) -> ApiError:
    code = str(exc)
    if code in _FALLBACK:
        return ApiError("ai_unavailable", details={"reason": code})
    return ApiError(code if code in ERROR_STATUS else "permission_denied")


@page_route(router, "POST", "/ai/connect/api-spec", spec=_WRITE, response_model=DraftOut)
async def create_api_draft(request: Request, body: DraftBody) -> DraftOut:
    principal = current_principal(request)
    db = request.app.state.db
    try:
        await _authorize(db, principal)
        # Async document job is not yet composed. Never store raw doc in a
        # draft/job payload to pretend that a secure background queue exists.
        if len(body.document) >= 60_000:
            raise AiError("ai_context_too_large")
        draft = extract_api(
            body.document,
            body.base_url,
            doc_format=body.doc_format,
            auth_type=body.auth_type,
            auth_name=body.auth_name,
            username=body.username,
            token_url=body.token_url,
            client_id=body.client_id,
        )
        request_id = UUID(request.state.request_id)
        suspect: tuple[str, ...] = ()
        try:
            local_prompt = assemble(
                "connect.api_spec",
                (DataBlock("document", "user-doc", {"document": body.document}, required=True),),
                request=body.hint,
            )
            suspect = local_prompt.suspect_refs
        except AiError:
            # Deterministic OpenAPI parsing remains available if model prompt
            # exceeds the budget; no provider is called for this fallback.
            pass
        provider, model, reason = "rules", "deterministic-api-v1", "ai_disabled"
        gateway = getattr(request.app.state, "ai_gateway", None)
        if isinstance(gateway, Gateway):
            caller = Caller(principal.tenant_id, principal.user_id, request_id)
            try:
                prompt = await api_document_prompt(db, caller, body.document, hint=body.hint)
                completion = await gateway.complete(caller, prompt, API_METADATA_SCHEMA)
                draft = merge_metadata(draft, completion.output)
                provider, model, reason = completion.provider, completion.model, ""
            except AiError as exc:
                if exc.code not in _FALLBACK and exc.code != "ai_context_too_large":
                    raise
                reason = exc.code
        if draft.format == "text" and reason:
            raise AiError(reason)
        # Recheck live permission and write only structured draft, never raw
        # documents, examples, literal credentials or user instructions.
        async with db.in_tenant(principal.tenant_id) as tx:
            await _active(tx, principal)
            await _feature(tx, principal)
            if suspect and not await tx.fetchval(
                """SELECT EXISTS(SELECT 1 FROM df.audit_log
                 WHERE action='ai.injection_suspect' AND request_id=$1)""",
                request_id,
            ):
                await record(
                    tx,
                    tenant_id=principal.tenant_id,
                    actor=Actor("member", str(principal.user_id)),
                    action="ai.injection_suspect",
                    target_type="ai_task",
                    target_id="connect.api_spec",
                    request_id=request_id,
                    detail={"refs": list(suspect)},
                )
            row = await tx.fetchrow(
                """INSERT INTO df.ai_drafts(tenant_id,kind,owner_id,input,content,checks,status,
                   provider,model,degraded_reason,created_at,expires_at)
                   VALUES($1,'api_spec',$2,$3::jsonb,$4::jsonb,$5::jsonb,'pending',$6,$7,$8,
                          statement_timestamp(),statement_timestamp()+interval '7 days')
                   RETURNING *""",
                principal.tenant_id,
                principal.user_id,
                json.dumps({"format": draft.format, "document_chars": len(body.document)}),
                json.dumps(draft.spec),
                json.dumps({"warnings": draft.warnings, "review_required": True}),
                provider,
                model,
                reason,
            )
            if row is None:
                raise AiError("ai_unavailable")
            return _view(row)
    except (AiError, SourceConflict, SpecFailure) as exc:
        raise _error(exc) from None


@page_route(router, "GET", "/ai/drafts/{id}", spec=LOGIN, response_model=DraftOut)
async def get_draft(request: Request, id: UUID) -> DraftOut:
    principal = current_principal(request)
    db = request.app.state.db
    try:
        async with db.in_tenant(principal.tenant_id) as tx:
            await _active(tx, principal)
            row = await tx.fetchrow(
                """SELECT * FROM df.ai_drafts WHERE id=$1 AND owner_id=$2
                   AND kind='api_spec' AND expires_at>clock_timestamp()""",
                id,
                principal.user_id,
            )
            if row is None:
                raise AiError("ai_job_not_found")
            return _view(row)
    except (AiError, SourceConflict) as exc:
        raise _error(exc) from None


@page_route(router, "POST", "/ai/connect/api-spec/try", spec=_WRITE, response_model=TrialResponse)
async def try_api_draft(request: Request, body: TrialBody) -> TrialResponse:
    principal = current_principal(request)
    db = request.app.state.db
    source_service = FileHttpSources(db, request.app.state.settings)
    try:
        if len(set(body.endpoints)) != len(body.endpoints) or set(body.params) - set(
            body.endpoints
        ):
            raise AiError("ai_input_unparsable")
        async with db.in_tenant(principal.tenant_id) as tx:
            await _active(tx, principal)
            await _feature(tx, principal)
            policy = await source_service._policy(tx)
        slots = {k: Secret(v.get_secret_value()) for k, v in body.credentials.items()}
        async with asyncio.timeout(60):
            results = await trial_reads(
                body.spec, {ep: body.params.get(ep, {}) for ep in body.endpoints}, slots, policy
            )
        # No DB transaction held during any external read; verify auth and
        # policy again before disclosing even limited metadata.
        async with db.in_tenant(principal.tenant_id) as tx:
            await _active(tx, principal)
            await _feature(tx, principal)
            if await source_service._policy(tx) != policy:
                raise SourceConflict("permission_denied")
        return TrialResponse(
            results=[
                TrialOut(
                    endpoint=r.endpoint,
                    ok=r.ok,
                    sample_fields=list(r.sample_fields),
                    error=TrialError(code=r.code) if r.code else None,
                )
                for r in results
            ],
            ai=AiMeta(provider="rules", model="deterministic-api-v1"),
        )
    except TimeoutError:
        raise ApiError("http_upstream_error") from None
    except (AiError, SourceConflict, SpecFailure) as exc:
        raise _error(exc) from None
