"""Adapter called only after P1-06 verifies callback JWT/installation/replay."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any
from uuid import UUID

from datafoundation.api.errors import ApiError

from .params import ActionFailure
from .runs import Actions, Run

_MESSAGES = {
    "action_changed": "动作定义或来源配置已变更，请重新发起",
    "source_disabled": "目标系统已停用",
    "permission_denied": "你已没有该动作的执行权限",
    "action_preview_stale": "数据已变化，请重新发起",
    "action_execution_failed": "目标系统未能执行该动作",
    "action_outcome_unknown": "结果未知，请到目标系统核实",
}


# This wire boundary ignores new optional metadata (03 §2.10; 12 §1.11)
# but never lets a callback rebind the already stored preview or token claims.
_EXECUTE_FIELDS = frozenset({"proposal_id", "tool", "confirmed_by", "confirmed_at"})
_CANCEL_FIELDS = frozenset({"proposal_id", "reason"})
_MEMBER_FIELDS = frozenset({"id", "name"})
_BINDING_FIELDS = frozenset(
    {
        "params",
        "parameters",
        "arguments",
        "target",
        "target_id",
        "target_url",
        "scope",
        "scopes",
        "tid",
        "iid",
        "cid",
        "sub",
        "pur",
        "act",
        "prv",
        "ref",
        "tenant_id",
        "installation_id",
        "client_id",
        "user_id",
        "member_id",
        "requested_by",
        "actor",
        "principal",
        "action",
        "action_id",
        "action_key",
        "external_ref",
        "idempotency_key",
        "token",
        "authorization",
        "access_token",
        "callback_url",
        "url",
        "id",
        "proposal_id",
        "tool",
        "confirmed_by",
        "confirmed_at",
        "reason",
    }
)
_MAX_CALLBACK_DEPTH = 64
_MAX_NUL_DETAILS = 50
_SAFE_FIELD_NAMES = _EXECUTE_FIELDS | _CANCEL_FIELDS | _MEMBER_FIELDS


def _fields_match(value: dict[str, Any], required: frozenset[str]) -> bool:
    # Reject explicit binding overrides, even when a mis-cased key is supplied.
    # All other additional values are ignored, not copied into a caller/run.
    return required <= value.keys() and not any(
        key.casefold() in _BINDING_FIELDS for key in value.keys() - required
    )


def _validate_wire_json(body: dict[str, Any]) -> None:
    # The actual HTTP decoder already rejects duplicate keys, invalid JSON and
    # >1 MiB. Bound depth even inside ignored metadata, and reject NUL anywhere
    # including escaped NUL in keys/strings (12-22). A legacy callback's shape
    # is at most two levels; the cap only constrains newly tolerated metadata.
    # Never echo attacker-controlled keys/values; report known paths and
    # sanitized unknown-field placeholders.
    nul: list[dict[str, str]] = []

    def record(path: str) -> None:
        if len(nul) < _MAX_NUL_DETAILS:
            nul.append({"field": path or "<unknown>", "message": "不得包含空字符"})

    def visit(value: Any, path: str, depth: int) -> None:
        if depth > _MAX_CALLBACK_DEPTH:
            raise ApiError("bad_request")
        if isinstance(value, dict):
            for key, child in value.items():
                if not isinstance(key, str):
                    raise ApiError("bad_request")
                safe = key if key in _SAFE_FIELD_NAMES else "<unknown>"
                child_path = f"{path}.{safe}" if path else safe
                if "\x00" in key:
                    record(child_path)
                visit(child, child_path, depth + 1)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, f"{path}[{index}]", depth + 1)
        elif isinstance(value, str) and "\x00" in value:
            record(path)

    visit(body, "", 0)
    if nul:
        raise ApiError("validation_failed", details=nul)


def _response(run: Run) -> dict[str, Any]:
    if run.status in ("expired", "canceled"):
        raise ApiError("preview_closed")
    if run.status == "running":
        return {
            "status": "running",
            "summary": "正在执行",
            "affected_rows": None,
            "completed_at": None,
        }
    if run.status == "succeeded":
        status, text, affected = "succeeded", "动作已执行", run.affected
    else:
        status, text, affected = "failed", _MESSAGES.get(run.code, "动作未能执行"), None
    return {
        "status": status,
        "summary": text,
        "affected_rows": affected,
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
    }


class ActionCallbacks:
    def __init__(self, actions: Actions, *, wait_seconds: float = 9.0) -> None:
        if not 0 <= wait_seconds <= 9:
            raise ValueError("callback wait must be bounded")
        self.actions = actions
        self.wait_seconds = wait_seconds

    async def handle(
        self,
        purpose: str,
        claims: dict[str, Any],
        ref: str,
        body: dict[str, Any],
        request: UUID,
        zens_request_id: str,
        idempotency_key: str | None,
    ) -> dict[str, Any]:
        try:
            tenant = UUID(claims["tid"])
            run = UUID(ref)
            installation = UUID(claims["iid"])
        except (ValueError, TypeError, KeyError):
            raise ApiError("preview_not_found") from None
        _validate_wire_json(body)
        proposal = body.get("proposal_id")
        if (
            not isinstance(proposal, str)
            or not 1 <= len(proposal) <= 128
            or (idempotency_key and proposal != idempotency_key)
        ):
            raise ApiError("bad_request")
        try:
            if purpose == "action":
                if not _fields_match(body, _EXECUTE_FIELDS) or body.get("tool") != "action_propose":
                    raise ApiError("bad_request")
                member = body.get("confirmed_by")
                if (
                    not isinstance(member, dict)
                    or not _fields_match(member, _MEMBER_FIELDS)
                    or member.get("id") != claims["sub"]
                ):
                    raise ApiError("unauthorized")
                try:
                    confirmed = datetime.fromisoformat(body["confirmed_at"])
                    if confirmed.tzinfo is None or not isinstance(member.get("name"), str):
                        raise ValueError
                    user = UUID(claims["sub"])
                except (ValueError, TypeError, KeyError):
                    raise ApiError("bad_request") from None
                caller = await self.actions.callback_caller(
                    tenant, user, request, run, zens_request_id
                )
                result = await self.actions.confirm(caller, run, external_ref=proposal)
                if result.status == "running" and self.wait_seconds:
                    try:
                        async with asyncio.timeout(self.wait_seconds):
                            while result.status == "running":
                                await asyncio.sleep(0.1)
                                result = await self.actions.status(tenant, run)
                    except TimeoutError:
                        pass
                return _response(result)
            if purpose == "cancel":
                if not _fields_match(body, _CANCEL_FIELDS) or body.get("reason") not in (
                    "cancelled",
                    "expired",
                ):
                    raise ApiError("bad_request")
                result = await self.actions.cancel_installation(
                    tenant, installation, request, run, body["reason"]
                )
                if result.status == "canceled":
                    status = "cancelled"
                elif result.status in ("expired", "rejected"):
                    status = "already_closed"
                else:
                    status = "already_executed"
                return {"status": status}
            raise ApiError("bad_request")
        except ActionFailure as exc:
            if exc.code == "action_run_not_found":
                raise ApiError("preview_not_found") from None
            if exc.code in ("preview_closed", "action_preview_expired"):
                raise ApiError("preview_closed") from None
            if exc.code == "action_running":
                return {
                    "status": "running",
                    "summary": "正在执行",
                    "affected_rows": None,
                    "completed_at": None,
                }
            # A persistence/programming fault must not be falsely reported
            # as a business success or a token failure.
            raise ApiError("internal_error") from None
