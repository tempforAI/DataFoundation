from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from datafoundation.actions.params import ActionFailure
from datafoundation.config import Secret
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.http import action as module
from datafoundation.connect.http.action import HttpAction
from datafoundation.connect.http.transport import HttpFailure, JsonResponse


def spec(**updates: Any) -> dict[str, Any]:
    return {
        "spec_version": 1,
        "base_url": "https://fixture.test",
        "auth": {"type": "bearer", "secret": "token"},
        "write_endpoints": [
            {
                "key": "send",
                "name": "Send",
                "method": "POST",
                "path": "/send/{{params.id}}",
                "body": {"v": "{{params.value}}"},
                "idempotency_header": "Idempotency-Key",
                "existence_check": {"path": "/exists/{{params.id}}"},
                "success": {"status": [200], "check": {"path": "$.ok", "ok_values": [True]}},
            }
        ],
        **updates,
    }


@pytest.mark.req("06:C-36")
@pytest.mark.asyncio
async def test_http_write_recorded_get_then_single_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    async def request(policy: EgressPolicy, method: str, url: str, **kwargs: Any) -> JsonResponse:
        calls.append((method, url, kwargs))
        return JsonResponse(200, {"ok": True}, (), None)

    monkeypatch.setattr(module, "request_json", request)
    action = HttpAction(spec(), {"token": Secret("fixture")}, EgressPolicy("single"))
    params = {"id": "one", "value": "sample"}
    preview = await action.preview("send", params)
    assert preview.path == "/send/{{params.id}}" and preview.body_digest and len(calls) == 1
    assert calls[0][0] == "GET" and httpx.URL(calls[0][1]).path == "/exists/one"
    outcome = await action.execute("send", params, "idem")
    assert outcome.status == "succeeded"
    assert calls[1][0] == "POST" and calls[1][2]["headers"]["Idempotency-Key"] == "idem"
    assert calls[1][2]["headers"]["Authorization"] == "Bearer fixture"
    assert calls[1][2]["body"] == {"v": "sample"}
    assert calls[1][2]["limits"].redirects == 0
    with pytest.raises(ActionFailure, match="action_target_not_found"):
        await action.preview("unknown", params)
    with pytest.raises(ActionFailure, match="action_params_invalid"):
        await action.preview("send", {})
    with pytest.raises(ActionFailure, match="action_params_invalid"):
        await action.execute("send", params, "\n")


@pytest.mark.security
@pytest.mark.req("06:C-36")
@pytest.mark.asyncio
async def test_retry_only_before_connect_and_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    action = HttpAction(spec(), {"token": Secret("fixture")}, EgressPolicy("single"))
    params = {"id": "one", "value": "sample"}
    calls = 0
    errors = [HttpFailure("dns_failed"), HttpFailure("connect_failed")]

    async def response(*args: Any, **kwargs: Any) -> JsonResponse:
        nonlocal calls
        calls += 1
        if errors:
            raise errors.pop(0)
        return JsonResponse(200, {"ok": True}, (), None)

    async def wait(delay: float) -> None:
        pass

    monkeypatch.setattr(asyncio, "sleep", wait)
    monkeypatch.setattr(module, "request_json", response)
    assert (await action.execute("send", params, "idem")).status == "succeeded" and calls == 3
    for exc, status in (
        (HttpFailure("timeout"), "unknown"),
        (HttpFailure("protocol_error"), "unknown"),
        (HttpFailure("egress_blocked"), "failed"),
    ):
        errors.append(exc)
        before = calls
        assert (await action.execute("send", params, "idem")).status == status
        assert calls == before + 1
    errors.extend([HttpFailure("connect_failed")] * 3)
    before = calls
    assert (await action.execute("send", params, "idem")).status == "failed" and calls == before + 3


@pytest.mark.req("06:C-36")
@pytest.mark.asyncio
async def test_http_action_failure_and_header_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    params = {"id": "one", "value": "sample"}
    action = HttpAction(spec(), {"token": Secret("fixture")}, EgressPolicy("single"))
    result = JsonResponse(404, None, (), None)

    async def response(*args: Any, **kwargs: Any) -> JsonResponse:
        return result

    monkeypatch.setattr(module, "request_json", response)
    with pytest.raises(ActionFailure, match="action_target_not_found"):
        await action.preview("send", params)
    assert (await action.execute("send", params, "idem")).status == "failed"
    result = JsonResponse(200, {"ok": False}, (), None)
    assert (await action.execute("send", params, "idem")).status == "failed"
    missing = HttpAction(spec(), {}, EgressPolicy("single"))
    assert (await missing.execute("send", params, "idem")).status == "failed"
    with pytest.raises(ActionFailure, match="action_target_not_found"):
        await missing.preview("send", params)
    collision = HttpAction(
        spec(
            auth={"type": "api_key", "in": "header", "name": "Idempotency-Key", "secret": "token"}
        ),
        {"token": Secret("fixture")},
        EgressPolicy("single"),
    )
    with pytest.raises(ActionFailure, match="validation_failed"):
        await collision.execute("send", params, "idem")
