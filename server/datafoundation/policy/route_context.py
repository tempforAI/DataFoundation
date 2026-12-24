"""Shared page-policy context and sanitized errors for permission handlers."""

from __future__ import annotations

from datetime import datetime
from typing import cast

from fastapi import Request
from pydantic import BaseModel, ConfigDict

from datafoundation.api.errors import ApiError
from datafoundation.api.routes import current_principal
from datafoundation.policy.decision import PolicyError
from datafoundation.policy.explain import VisibilityProvider
from datafoundation.policy.meta import MetaDenied
from datafoundation.policy.repository import (
    Snapshot,
    SnapshotCache,
    load_snapshot,
    new_snapshot_cache,
)
from datafoundation.policy.service import PolicyConflict
from datafoundation.store import Database


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _db(request: Request) -> Database:
    return cast(Database, request.app.state.db)


def _now(request: Request) -> datetime:
    return cast(datetime, request.app.state.clock.now())


def _provider(request: Request) -> VisibilityProvider | None:
    return cast(VisibilityProvider | None, getattr(request.app.state, "policy_visibility", None))


def _error(exc: PolicyError, default: str = "policy_error") -> ApiError:
    code = str(exc)
    if isinstance(exc, PolicyConflict):
        return ApiError("version_conflict")
    if isinstance(exc, MetaDenied):
        if code.startswith("grant_exceeds_own"):
            return ApiError("grant_exceeds_own", details={"exceeds": code.partition(":")[2]})
        return ApiError(
            "self_grant_forbidden" if code == "self_grant_forbidden" else "permission_denied"
        )
    if code in {
        "dataset_not_found",
        "attribute_in_use",
        "zens_unavailable",
        "inherit_set_too_large",
    }:
        return ApiError(code)
    if code in {"member unavailable", "app unavailable"}:
        return ApiError("subject_not_found")
    if code == "organization unavailable":
        return ApiError("org_snapshot_stale")
    if default == "grant_invalid":
        return ApiError(
            default,
            details={
                "problems": [{"path": "grant", "code": "bad_filter", "message": "授权规格不合法"}]
            },
        )
    return ApiError(default)


def _snapshot_cache(request: Request) -> SnapshotCache:
    cache = getattr(request.app.state, "policy_snapshot_cache", None)
    if cache is None:
        cache = new_snapshot_cache()
        request.app.state.policy_snapshot_cache = cache
    return cast(SnapshotCache, cache)


async def _snapshot(request: Request, channel: str = "web") -> Snapshot:
    p = current_principal(request)
    age = min(900, int(request.app.state.settings.org_max_stale_seconds))
    try:
        return await load_snapshot(
            _db(request),
            p.tenant_id,
            p.user_id,
            channel,
            stale_seconds=age,
            cache=_snapshot_cache(request),
        )
    except PolicyError as exc:
        raise _error(exc) from None


def _as_list(value: object) -> list[object]:
    if value is None:
        return []
    return list(value) if isinstance(value, tuple) else [value]
