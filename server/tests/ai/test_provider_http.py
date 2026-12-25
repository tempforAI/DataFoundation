from __future__ import annotations

from typing import Any

import pytest

from datafoundation.ai.context import assemble
from datafoundation.ai.errors import AiError
from datafoundation.ai.provider_http import HttpProvider
from datafoundation.config import Secret
from datafoundation.connect.egress import EgressPolicy
from datafoundation.connect.http.transport import HttpFailure, JsonResponse


class Wire:
    def __init__(self, response: JsonResponse) -> None:
        self.reply = response
        self.calls: list[dict[str, Any]] = []
        self.fail = False

    async def __call__(self, policy: Any, method: str, url: str, **kwargs: Any) -> JsonResponse:
        self.calls.append({"url": url, "method": method, **kwargs})
        if self.fail:
            raise HttpFailure("timeout")
        return self.reply


@pytest.mark.asyncio
async def test_openai_emit_contract_synthetic_wire() -> None:
    key = "SYNTHETIC_TEST_KEY_NOT_REAL_123"
    response: dict[str, Any] = {
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {"name": "emit", "arguments": '{"answer":"ok"}'},
                        }
                    ]
                },
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }
    wire = Wire(JsonResponse(200, response, (), None))
    provider = HttpProvider(
        "openai_compatible",
        "fixture",
        "https://fixture.test/v1",
        Secret(key),
        EgressPolicy("single"),
        wire=wire,
    )
    p = assemble("connect.api_spec", ())
    out = await provider.complete(p, {"type": "object"})
    assert out.text == '{"answer":"ok"}' and out.input_tokens == 10 and out.usage_known
    call = wire.calls[0]
    assert call["headers"]["Authorization"] == "Bearer " + key and call["limits"].redirects == 0
    assert call["url"] == "https://fixture.test/v1/chat/completions"
    assert call["body"]["tool_choice"]["function"]["name"] == "emit"
    assert "max_tokens" not in call["body"] and key not in repr(provider)
    for reason, status in [("length", "truncated"), ("content_filter", "refused")]:
        response["choices"][0]["finish_reason"] = reason
        assert (await provider.complete(p, {})).outcome == status
    wire.reply = JsonResponse(401, None, (), None)
    unauthorized = await provider.complete(p, {})
    assert (
        unauthorized.outcome == "error"
        and not unauthorized.retryable
        and not unauthorized.usage_known
    )
    wire.reply = JsonResponse(503, None, (), "2")
    retry = await provider.complete(p, {})
    assert retry.retryable and retry.retry_after == 2 and not retry.usage_known
    wire.fail = True
    assert (await provider.complete(p, {})).retryable
    for invalid in ("https://user:password@fixture.test", "https://fixture.test/?secret=x"):
        with pytest.raises(AiError, match="ai_unavailable"):
            HttpProvider(
                "openai_compatible",
                "fixture",
                invalid,
                Secret(key),
                EgressPolicy("single"),
                wire=wire,
            )


@pytest.mark.asyncio
async def test_anthropic_emit_refusal_and_usage_cache() -> None:
    response: dict[str, Any] = {
        "content": [{"type": "tool_use", "name": "emit", "input": {"answer": "ok"}}],
        "stop_reason": "tool_use",
        "usage": {
            "input_tokens": 2,
            "output_tokens": 3,
            "cache_creation_input_tokens": 4,
            "cache_read_input_tokens": 5,
        },
    }
    wire = Wire(JsonResponse(200, response, (), None))
    provider = HttpProvider(
        "anthropic",
        "fixture",
        "https://fixture.test",
        Secret("fake-fixture"),
        EgressPolicy("single"),
        wire=wire,
    )
    p = assemble("connect.api_spec", ())
    reply = await provider.complete(p, {}, ("error",))
    assert reply.input_tokens == 11 and reply.output_tokens == 3
    assert wire.calls[0]["body"]["tool_choice"] == {"type": "tool", "name": "emit"}
    assert wire.calls[0]["body"]["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert wire.calls[0]["body"]["max_tokens"] == p.max_output
    for reason, status in [("max_tokens", "truncated"), ("refusal", "refused")]:
        response["stop_reason"] = reason
        assert (await provider.complete(p, {})).outcome == status
    response["stop_reason"] = "tool_use"
    response["content"] = [{"type": "tool_use", "name": "other", "input": {}}]
    assert (await provider.complete(p, {})).outcome == "invalid_output"
